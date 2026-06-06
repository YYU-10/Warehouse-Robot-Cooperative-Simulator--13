import time
import heapq
import threading
import uuid
import json
import queue
from collections import defaultdict
from enum import Enum
from flask import Flask, render_template, jsonify, request, Response

app = Flask(__name__)

# --- Enums ---

class RobotStatus(Enum):
    IDLE = "idle"
    MOVING = "moving"
    PICKING = "picking"
    DELIVERING = "delivering"
    CHARGING = "charging"

class TaskStatus(Enum):
    PENDING = "pending"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

class CellType(Enum):
    EMPTY = 0
    SHELF = 1
    WALL = 2
    CHARGING = 3
    DROPOFF = 4

# --- Warehouse Map ---

WAREHOUSE_WIDTH = 30
WAREHOUSE_HEIGHT = 20

def create_default_map():
    grid = [[CellType.EMPTY.value] * WAREHOUSE_WIDTH for _ in range(WAREHOUSE_HEIGHT)]
    for x in range(WAREHOUSE_WIDTH):
        grid[0][x] = CellType.WALL.value
        grid[WAREHOUSE_HEIGHT - 1][x] = CellType.WALL.value
    for y in range(WAREHOUSE_HEIGHT):
        grid[y][0] = CellType.WALL.value
        grid[y][WAREHOUSE_WIDTH - 1] = CellType.WALL.value
    shelf_rows = [3, 4, 7, 8, 11, 12, 15, 16]
    for row in shelf_rows:
        for col in range(3, 27, 3):
            if col < WAREHOUSE_WIDTH - 1:
                grid[row][col] = CellType.SHELF.value
                if col + 1 < WAREHOUSE_WIDTH - 1:
                    grid[row][col + 1] = CellType.SHELF.value
    grid[1][1] = CellType.CHARGING.value
    grid[1][2] = CellType.CHARGING.value
    grid[2][1] = CellType.CHARGING.value
    grid[2][2] = CellType.CHARGING.value
    grid[1][WAREHOUSE_WIDTH - 2] = CellType.DROPOFF.value
    grid[1][WAREHOUSE_WIDTH - 3] = CellType.DROPOFF.value
    grid[2][WAREHOUSE_WIDTH - 2] = CellType.DROPOFF.value
    grid[2][WAREHOUSE_WIDTH - 3] = CellType.DROPOFF.value
    grid[WAREHOUSE_HEIGHT - 2][WAREHOUSE_WIDTH - 2] = CellType.DROPOFF.value
    grid[WAREHOUSE_HEIGHT - 2][WAREHOUSE_WIDTH - 3] = CellType.DROPOFF.value
    return grid

# --- Global State ---

warehouse = {
    "width": WAREHOUSE_WIDTH,
    "height": WAREHOUSE_HEIGHT,
    "grid": create_default_map()
}

robots = {}
tasks = {}
logs = []
simulation = {
    "running": False,
    "speed": 1.0,
    "tick": 0,
    "version": 0
}
lock = threading.Lock()

# SSE clients
sse_clients = []
sse_clients_lock = threading.Lock()

def broadcast_state():
    """Push state to all SSE clients after every mutation."""
    simulation["version"] += 1
    data = json.dumps({
        "warehouse": {"width": warehouse["width"], "height": warehouse["height"]},
        "robots": robots,
        "tasks": tasks,
        "simulation": simulation,
        "logs": logs[-80:]
    })
    msg = f"data: {data}\n\n"
    dead = []
    with sse_clients_lock:
        for q in sse_clients:
            try:
                q.put_nowait(msg)
            except Exception:
                dead.append(q)
        for q in dead:
            sse_clients.remove(q)

def add_log(message, level="info"):
    entry = {
        "id": str(uuid.uuid4())[:8],
        "time": time.strftime("%H:%M:%S"),
        "tick": simulation["tick"],
        "message": message,
        "level": level
    }
    logs.append(entry)
    if len(logs) > 300:
        logs.pop(0)

def init_robots():
    colors = ["#FF6B6B", "#4ECDC4", "#45B7D1", "#96CEB4", "#FFEAA7", "#DDA0DD"]
    names = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta"]
    positions = [(1, 1), (2, 1), (1, 2), (2, 2), (1, 3), (2, 3)]
    for i in range(4):
        rid = f"robot_{i}"
        robots[rid] = {
            "id": rid,
            "name": names[i],
            "color": colors[i],
            "x": positions[i][0],
            "y": positions[i][1],
            "status": RobotStatus.IDLE.value,
            "battery": 100,
            "path": [],
            "current_task": None,
            "tasks_completed": 0,
            "trail": [],
            "wait_ticks": 0
        }
    add_log("系统初始化完成，4台机器人就绪", "success")

init_robots()

# --- Pathfinding (A*) ---

def heuristic(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])

def get_neighbors(x, y):
    neighbors = []
    for dx, dy in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
        nx, ny = x + dx, y + dy
        if 0 <= nx < WAREHOUSE_WIDTH and 0 <= ny < WAREHOUSE_HEIGHT:
            neighbors.append((nx, ny))
    return neighbors

def find_path(start, end, robot_id=None, extra_obstacles=None):
    """A* pathfinding with dynamic robot avoidance.
    extra_obstacles: set of (x,y) positions to treat as blocked (reserved by other robots).
    """
    sx, sy = start
    ex, ey = end
    if not (0 <= ex < WAREHOUSE_WIDTH and 0 <= ey < WAREHOUSE_HEIGHT):
        return []
    if warehouse["grid"][ey][ex] == CellType.WALL.value:
        return []
    if extra_obstacles is None:
        extra_obstacles = set()
    open_set = []
    heapq.heappush(open_set, (0, sx, sy))
    came_from = {}
    g_score = {(sx, sy): 0}
    closed_set = set()
    while open_set:
        _, cx, cy = heapq.heappop(open_set)
        if (cx, cy) == (ex, ey):
            path = []
            current = (ex, ey)
            while current in came_from:
                path.append(current)
                current = came_from[current]
            path.reverse()
            return path
        if (cx, cy) in closed_set:
            continue
        closed_set.add((cx, cy))
        for nx, ny in get_neighbors(cx, cy):
            if (nx, ny) in closed_set:
                continue
            cell = warehouse["grid"][ny][nx]
            if cell == CellType.WALL.value or cell == CellType.SHELF.value:
                if not ((nx, ny) == (ex, ey) and cell == CellType.SHELF.value):
                    continue
            if (nx, ny) in extra_obstacles:
                continue
            # Treat other robot positions as obstacles
            blocked = False
            if robot_id:
                for rid, r in robots.items():
                    if rid != robot_id and r["x"] == nx and r["y"] == ny:
                        blocked = True
                        break
            if blocked:
                continue
            tentative_g = g_score[(cx, cy)] + 1
            if tentative_g < g_score.get((nx, ny), float('inf')):
                came_from[(nx, ny)] = (cx, cy)
                g_score[(nx, ny)] = tentative_g
                f = tentative_g + heuristic((nx, ny), (ex, ey))
                heapq.heappush(open_set, (f, nx, ny))
    # Fallback: ignore dynamic obstacles
    return find_path_ignore_robots(start, end)

def find_path_ignore_robots(start, end):
    sx, sy = start
    ex, ey = end
    open_set = []
    heapq.heappush(open_set, (0, sx, sy))
    came_from = {}
    g_score = {(sx, sy): 0}
    closed_set = set()
    while open_set:
        _, cx, cy = heapq.heappop(open_set)
        if (cx, cy) == (ex, ey):
            path = []
            current = (ex, ey)
            while current in came_from:
                path.append(current)
                current = came_from[current]
            path.reverse()
            return path
        if (cx, cy) in closed_set:
            continue
        closed_set.add((cx, cy))
        for nx, ny in get_neighbors(cx, cy):
            if (nx, ny) in closed_set:
                continue
            cell = warehouse["grid"][ny][nx]
            if cell == CellType.WALL.value or cell == CellType.SHELF.value:
                if not ((nx, ny) == (ex, ey)):
                    continue
            tentative_g = g_score[(cx, cy)] + 1
            if tentative_g < g_score.get((nx, ny), float('inf')):
                came_from[(nx, ny)] = (cx, cy)
                g_score[(nx, ny)] = tentative_g
                f = tentative_g + heuristic((nx, ny), (ex, ey))
                heapq.heappush(open_set, (f, nx, ny))
    return []

# --- Task Assignment ---

def find_nearest_idle_robot(target_x, target_y):
    best = None
    best_dist = float('inf')
    for robot in robots.values():
        if robot["status"] == RobotStatus.IDLE.value:
            dist = abs(robot["x"] - target_x) + abs(robot["y"] - target_y)
            if dist < best_dist:
                best_dist = dist
                best = robot
    return best

def assign_tasks():
    pending = [(tid, t) for tid, t in tasks.items() if t["status"] == TaskStatus.PENDING.value]
    if not pending:
        return
    pending.sort(key=lambda x: -x[1]["priority"])
    for tid, task in pending:
        robot = find_nearest_idle_robot(task["target_x"], task["target_y"])
        if robot:
            target = find_accessible_neighbor(task["target_x"], task["target_y"], robot["id"])
            if not target:
                target = (task["target_x"], task["target_y"])
            path = find_path((robot["x"], robot["y"]), target, robot["id"])
            if path:
                robot["status"] = RobotStatus.MOVING.value
                robot["path"] = path
                robot["current_task"] = tid
                robot["wait_ticks"] = 0
                task["status"] = TaskStatus.ASSIGNED.value
                task["assigned_robot"] = robot["id"]
                add_log(
                    f"[调度] 任务[{task['name']}](P{task['priority']}) → {robot['name']} | "
                    f"起点({robot['x']},{robot['y']}) 终点({target[0]},{target[1]}) 路径{len(path)}步",
                    "info"
                )
            else:
                add_log(
                    f"[调度失败] 任务[{task['name']}] 目标({task['target_x']},{task['target_y']}) "
                    f"无法从 {robot['name']}({robot['x']},{robot['y']}) 规划可达路径",
                    "error"
                )
        else:
            break

def find_accessible_neighbor(x, y, robot_id):
    best = None
    best_dist = float('inf')
    for dx, dy in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
        nx, ny = x + dx, y + dy
        if 0 <= nx < WAREHOUSE_WIDTH and 0 <= ny < WAREHOUSE_HEIGHT:
            cell = warehouse["grid"][ny][nx]
            if cell != CellType.WALL.value and cell != CellType.SHELF.value:
                # Prefer the neighbor closest to the robot
                if robot_id in robots:
                    r = robots[robot_id]
                    dist = abs(nx - r["x"]) + abs(ny - r["y"])
                    if dist < best_dist:
                        best_dist = dist
                        best = (nx, ny)
                else:
                    return (nx, ny)
    return best

# --- Collision Detection & Resolution (rewritten) ---

def detect_and_resolve_collisions():
    """Comprehensive collision handling:
    1. Two robots targeting same next cell (intersection conflict)
    2. Two robots swapping positions (head-on conflict)
    3. Robot moving into a stationary robot's cell (static block)
    Resolves by priority: robot with longer remaining path yields; ties broken by ID.
    """
    moving_robots = [(rid, r) for rid, r in robots.items()
                     if r["status"] in (RobotStatus.MOVING.value, RobotStatus.DELIVERING.value)
                     and r["path"]]
    if len(moving_robots) < 2:
        return

    # Build next-move map: robot_id -> intended next position
    intended = {}
    for rid, robot in moving_robots:
        intended[rid] = tuple(robot["path"][0])

    resolved = set()

    # --- Check 1: Intersection conflict (two+ robots want same cell) ---
    target_map = defaultdict(list)
    for rid, pos in intended.items():
        target_map[pos].append(rid)
    for pos, rids in target_map.items():
        if len(rids) > 1:
            # Robot with shorter remaining path gets priority (closer to goal)
            rids_sorted = sorted(rids, key=lambda r: len(robots[r]["path"]))
            winner = rids_sorted[0]
            losers = rids_sorted[1:]
            for loser_id in losers:
                if loser_id in resolved:
                    continue
                resolved.add(loser_id)
                loser = robots[loser_id]
                _resolve_conflict(loser, loser_id, robots[winner]["name"], "交叉冲突")

    # --- Check 2: Swap conflict (A wants B's cell, B wants A's cell) ---
    for i, (rid_a, robot_a) in enumerate(moving_robots):
        if rid_a in resolved:
            continue
        pos_a = (robot_a["x"], robot_a["y"])
        next_a = intended.get(rid_a)
        if not next_a:
            continue
        for rid_b, robot_b in moving_robots[i+1:]:
            if rid_b in resolved:
                continue
            pos_b = (robot_b["x"], robot_b["y"])
            next_b = intended.get(rid_b)
            if not next_b:
                continue
            # Swap: A goes to B's position AND B goes to A's position
            if next_a == pos_b and next_b == pos_a:
                # The one with longer path yields
                if len(robot_a["path"]) >= len(robot_b["path"]):
                    loser_id, winner_name = rid_a, robot_b["name"]
                else:
                    loser_id, winner_name = rid_b, robot_a["name"]
                if loser_id not in resolved:
                    resolved.add(loser_id)
                    _resolve_conflict(robots[loser_id], loser_id, winner_name, "对向冲突")

    # --- Check 3: Static block (moving into a stationary/picking robot) ---
    for rid, robot in moving_robots:
        if rid in resolved:
            continue
        next_pos = intended.get(rid)
        if not next_pos:
            continue
        for other_id, other in robots.items():
            if other_id == rid:
                continue
            if (other["x"], other["y"]) == next_pos:
                if other_id not in intended:
                    # other is stationary
                    resolved.add(rid)
                    _resolve_conflict(robot, rid, other["name"], "静态阻塞")
                    break

def _resolve_conflict(robot, robot_id, other_name, conflict_type):
    """Attempt to replan the path for the yielding robot. If replan fails, wait."""
    robot["wait_ticks"] = robot.get("wait_ticks", 0) + 1
    # Try replanning with the other robot's position as extra obstacle
    if robot["current_task"] and robot["current_task"] in tasks:
        task = tasks[robot["current_task"]]
        target = find_accessible_neighbor(task["target_x"], task["target_y"], robot_id)
        if not target:
            target = (task["target_x"], task["target_y"])
        # Add occupied cells as extra obstacles
        obstacles = set()
        for other_id, other in robots.items():
            if other_id != robot_id:
                obstacles.add((other["x"], other["y"]))
                if other["path"]:
                    obstacles.add(tuple(other["path"][0]))
        new_path = find_path((robot["x"], robot["y"]), target, robot_id, extra_obstacles=obstacles)
        if new_path and new_path != robot["path"]:
            old_len = len(robot["path"])
            robot["path"] = new_path
            robot["wait_ticks"] = 0
            add_log(
                f"[避让] {robot['name']} {conflict_type}→重规划 | "
                f"避让{other_name} 新路径{len(new_path)}步(原{old_len}步)",
                "warning"
            )
        else:
            # Cannot replan, wait one tick
            robot["path"].insert(0, (robot["x"], robot["y"]))
            if robot["wait_ticks"] <= 3 or robot["wait_ticks"] % 5 == 0:
                add_log(
                    f"[等待] {robot['name']} {conflict_type}→等待1步 | "
                    f"被{other_name}阻塞 已等待{robot['wait_ticks']}步",
                    "warning"
                )
    else:
        robot["path"].insert(0, (robot["x"], robot["y"]))

# --- Simulation Tick ---

def simulation_tick():
    if not simulation["running"]:
        return
    simulation["tick"] += 1
    # Assign pending tasks
    assign_tasks()
    # Collision detection and resolution
    detect_and_resolve_collisions()
    # Move robots
    for rid, robot in robots.items():
        if robot["status"] in (RobotStatus.MOVING.value, RobotStatus.DELIVERING.value) and robot["path"]:
            next_pos = robot["path"][0]
            # Final safety check: don't step on another robot
            occupied = False
            for other_id, other in robots.items():
                if other_id != rid and other["x"] == next_pos[0] and other["y"] == next_pos[1]:
                    occupied = True
                    break
            if not occupied:
                robot["path"].pop(0)
                robot["x"] = next_pos[0]
                robot["y"] = next_pos[1]
                robot["trail"].append({"x": next_pos[0], "y": next_pos[1], "tick": simulation["tick"]})
                if len(robot["trail"]) > 50:
                    robot["trail"].pop(0)
                robot["battery"] = max(0, robot["battery"] - 0.2)
                robot["wait_ticks"] = 0
            else:
                robot["wait_ticks"] = robot.get("wait_ticks", 0) + 1
                if robot["wait_ticks"] == 3:
                    add_log(
                        f"[阻塞] {robot['name']} 连续等待3步，尝试强制重规划",
                        "error"
                    )
                    _force_replan(robot, rid)

            # Check if path completed
            if not robot["path"]:
                _handle_arrival(robot, rid)

        # Battery management
        if robot["status"] == RobotStatus.IDLE.value and robot["battery"] < 30:
            charging_pos = find_nearest_charging(robot["x"], robot["y"])
            if charging_pos:
                path = find_path((robot["x"], robot["y"]), charging_pos, rid)
                if path:
                    robot["path"] = path
                    robot["status"] = RobotStatus.CHARGING.value
                    add_log(
                        f"[充电] {robot['name']} 电量{robot['battery']:.0f}% 前往充电站({charging_pos[0]},{charging_pos[1]})",
                        "warning"
                    )

        if warehouse["grid"][robot["y"]][robot["x"]] == CellType.CHARGING.value:
            robot["battery"] = min(100, robot["battery"] + 2)
            if robot["battery"] >= 95 and robot["status"] == RobotStatus.CHARGING.value:
                robot["status"] = RobotStatus.IDLE.value
                add_log(f"[充电] {robot['name']} 充电完成 电量{robot['battery']:.0f}%", "success")

    # Broadcast updated state to SSE clients
    broadcast_state()

def _force_replan(robot, rid):
    """Force replan ignoring all current robot positions."""
    if robot["current_task"] and robot["current_task"] in tasks:
        task = tasks[robot["current_task"]]
        target = find_accessible_neighbor(task["target_x"], task["target_y"], rid)
        if not target:
            target = (task["target_x"], task["target_y"])
        new_path = find_path_ignore_robots((robot["x"], robot["y"]), target)
        if new_path:
            robot["path"] = new_path
            robot["wait_ticks"] = 0
            add_log(
                f"[重规划] {robot['name']} 强制重新寻路成功 新路径{len(new_path)}步",
                "info"
            )

def _handle_arrival(robot, rid):
    """Handle robot arriving at path destination."""
    if robot["current_task"] and robot["current_task"] in tasks:
        task = tasks[robot["current_task"]]
        if task["status"] == TaskStatus.ASSIGNED.value:
            task["status"] = TaskStatus.IN_PROGRESS.value
            robot["status"] = RobotStatus.PICKING.value
            add_log(
                f"[执行] {robot['name']} 到达货架({robot['x']},{robot['y']}) 开始取货 | 任务[{task['name']}]",
                "info"
            )
            # Plan path to drop-off
            dropoff = find_nearest_dropoff(robot["x"], robot["y"])
            if dropoff:
                path = find_path((robot["x"], robot["y"]), dropoff, rid)
                if path:
                    robot["path"] = path
                    robot["status"] = RobotStatus.DELIVERING.value
                    add_log(
                        f"[配送] {robot['name']} 取货完成 → 出货区({dropoff[0]},{dropoff[1]}) 路径{len(path)}步",
                        "info"
                    )
                else:
                    add_log(
                        f"[异常] {robot['name']} 无法规划到出货区的路径",
                        "error"
                    )
            else:
                add_log(f"[异常] 未找到可用出货区", "error")
        elif task["status"] == TaskStatus.IN_PROGRESS.value:
            task["status"] = TaskStatus.COMPLETED.value
            task["completed_tick"] = simulation["tick"]
            elapsed = simulation["tick"] - task["created_tick"]
            robot["status"] = RobotStatus.IDLE.value
            robot["current_task"] = None
            robot["tasks_completed"] += 1
            add_log(
                f"[完成] {robot['name']} 完成任务[{task['name']}] | "
                f"耗时{elapsed}步 累计完成{robot['tasks_completed']}个",
                "success"
            )
    else:
        robot["status"] = RobotStatus.IDLE.value
        robot["current_task"] = None

def find_nearest_dropoff(x, y):
    best = None
    best_dist = float('inf')
    for row in range(WAREHOUSE_HEIGHT):
        for col in range(WAREHOUSE_WIDTH):
            if warehouse["grid"][row][col] == CellType.DROPOFF.value:
                dist = abs(col - x) + abs(row - y)
                if dist < best_dist:
                    best_dist = dist
                    best = (col, row)
    return best

def find_nearest_charging(x, y):
    best = None
    best_dist = float('inf')
    for row in range(WAREHOUSE_HEIGHT):
        for col in range(WAREHOUSE_WIDTH):
            if warehouse["grid"][row][col] == CellType.CHARGING.value:
                dist = abs(col - x) + abs(row - y)
                if dist < best_dist:
                    best_dist = dist
                    best = (col, row)
    return best

# --- Simulation Thread ---

sim_thread = None
sim_stop_event = threading.Event()

def simulation_loop():
    while not sim_stop_event.is_set():
        try:
            with lock:
                if simulation["running"]:
                    simulation_tick()
        except Exception as e:
            import traceback
            print(f"Simulation error: {e}")
            traceback.print_exc()
        time.sleep(0.5 / simulation["speed"])

def start_simulation_thread():
    global sim_thread
    if sim_thread is None or not sim_thread.is_alive():
        sim_stop_event.clear()
        sim_thread = threading.Thread(target=simulation_loop, daemon=True)
        sim_thread.start()

# --- Flask Routes ---

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/state')
def get_state():
    with lock:
        return jsonify({
            "warehouse": warehouse,
            "robots": robots,
            "tasks": tasks,
            "simulation": simulation,
            "logs": logs[-80:]
        })

@app.route('/api/stream')
def stream():
    """Server-Sent Events endpoint for real-time state push."""
    def event_stream(client_queue):
        # Send initial state immediately
        with lock:
            data = json.dumps({
                "warehouse": warehouse,
                "robots": robots,
                "tasks": tasks,
                "simulation": simulation,
                "logs": logs[-80:]
            })
        yield f"data: {data}\n\n"
        while True:
            try:
                msg = client_queue.get(timeout=30)
                yield msg
            except Exception:
                # Send keepalive
                yield ": keepalive\n\n"

    client_queue = queue.Queue(maxsize=50)
    with sse_clients_lock:
        sse_clients.append(client_queue)

    def cleanup():
        with sse_clients_lock:
            if client_queue in sse_clients:
                sse_clients.remove(client_queue)

    response = Response(event_stream(client_queue), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['X-Accel-Buffering'] = 'no'
    response.headers['Connection'] = 'keep-alive'
    response.call_on_close(cleanup)
    return response

@app.route('/api/simulation/start', methods=['POST'])
def start_sim():
    with lock:
        was_running = simulation["running"]
        simulation["running"] = True
        if not was_running:
            add_log(f"[系统] 模拟开始运行 (Tick={simulation['tick']}, 速度={simulation['speed']}x)", "success")
        broadcast_state()
    start_simulation_thread()
    return jsonify({"status": "running"})

@app.route('/api/simulation/pause', methods=['POST'])
def pause_sim():
    with lock:
        simulation["running"] = False
        active_count = sum(1 for t in tasks.values() if t["status"] in (TaskStatus.ASSIGNED.value, TaskStatus.IN_PROGRESS.value))
        add_log(
            f"[系统] 模拟已暂停 Tick={simulation['tick']} | 活跃任务:{active_count} "
            f"机器人状态: {_robot_status_summary()}",
            "info"
        )
        broadcast_state()
    return jsonify({"status": "paused"})

@app.route('/api/simulation/resume', methods=['POST'])
def resume_sim():
    with lock:
        simulation["running"] = True
        add_log(f"[系统] 模拟恢复运行 从Tick={simulation['tick']}继续", "success")
        broadcast_state()
    start_simulation_thread()
    return jsonify({"status": "running"})

@app.route('/api/simulation/reset', methods=['POST'])
def reset_sim():
    with lock:
        simulation["running"] = False
        simulation["tick"] = 0
        simulation["version"] = 0
        tasks.clear()
        logs.clear()
        robots.clear()
        init_robots()
        broadcast_state()
    return jsonify({"status": "reset"})

@app.route('/api/simulation/speed', methods=['POST'])
def set_speed():
    data = request.json
    with lock:
        old_speed = simulation["speed"]
        simulation["speed"] = max(0.5, min(5.0, data.get("speed", 1.0)))
        if old_speed != simulation["speed"]:
            add_log(f"[系统] 速度调整 {old_speed}x → {simulation['speed']}x", "info")
        broadcast_state()
    return jsonify({"speed": simulation["speed"]})

@app.route('/api/task/create', methods=['POST'])
def create_task():
    data = request.json
    tid = f"task_{uuid.uuid4().hex[:8]}"
    with lock:
        task = {
            "id": tid,
            "name": data.get("name", f"任务-{len(tasks)+1}"),
            "target_x": data.get("target_x", 5),
            "target_y": data.get("target_y", 5),
            "priority": data.get("priority", 1),
            "status": TaskStatus.PENDING.value,
            "assigned_robot": None,
            "created_tick": simulation["tick"],
            "completed_tick": None
        }
        tasks[tid] = task
        add_log(
            f"[任务] 新建[{task['name']}] P{task['priority']} "
            f"目标({task['target_x']},{task['target_y']}) Tick={simulation['tick']}",
            "info"
        )
        broadcast_state()
    return jsonify(task)

@app.route('/api/task/batch', methods=['POST'])
def create_batch_tasks():
    import random
    with lock:
        shelf_positions = []
        for row in range(WAREHOUSE_HEIGHT):
            for col in range(WAREHOUSE_WIDTH):
                if warehouse["grid"][row][col] == CellType.SHELF.value:
                    shelf_positions.append((col, row))
        created = []
        count = request.json.get("count", 5) if request.json else 5
        for i in range(min(count, 10)):
            pos = random.choice(shelf_positions)
            tid = f"task_{uuid.uuid4().hex[:8]}"
            task = {
                "id": tid,
                "name": f"拣货-{simulation['tick']}-{i+1}",
                "target_x": pos[0],
                "target_y": pos[1],
                "priority": random.randint(1, 5),
                "status": TaskStatus.PENDING.value,
                "assigned_robot": None,
                "created_tick": simulation["tick"],
                "completed_tick": None
            }
            tasks[tid] = task
            created.append(task)
        add_log(f"[任务] 批量创建{len(created)}个拣货任务 优先级范围P1-P5", "info")
        broadcast_state()
    return jsonify(created)

@app.route('/api/task/<task_id>/cancel', methods=['POST'])
def cancel_task(task_id):
    with lock:
        if task_id in tasks:
            task = tasks[task_id]
            if task["status"] in [TaskStatus.PENDING.value, TaskStatus.ASSIGNED.value]:
                old_status = task["status"]
                task["status"] = TaskStatus.CANCELLED.value
                if task["assigned_robot"] and task["assigned_robot"] in robots:
                    robot = robots[task["assigned_robot"]]
                    robot["status"] = RobotStatus.IDLE.value
                    robot["path"] = []
                    robot["current_task"] = None
                    add_log(
                        f"[取消] 任务[{task['name']}]已取消(原状态:{old_status}) "
                        f"{robot['name']}已释放",
                        "warning"
                    )
                else:
                    add_log(f"[取消] 任务[{task['name']}]已取消(未分配)", "warning")
                broadcast_state()
                return jsonify({"status": "cancelled"})
    return jsonify({"error": "task not found"}), 404

@app.route('/api/robot/<robot_id>/replan', methods=['POST'])
def replan_robot(robot_id):
    with lock:
        if robot_id in robots:
            robot = robots[robot_id]
            if robot["current_task"] and robot["current_task"] in tasks:
                task = tasks[robot["current_task"]]
                target = find_accessible_neighbor(task["target_x"], task["target_y"], robot_id)
                if not target:
                    target = (task["target_x"], task["target_y"])
                old_len = len(robot["path"])
                new_path = find_path((robot["x"], robot["y"]), target, robot_id)
                if new_path:
                    robot["path"] = new_path
                    robot["wait_ticks"] = 0
                    add_log(
                        f"[手动重规划] {robot['name']} 新路径{len(new_path)}步(原{old_len}步) "
                        f"目标({target[0]},{target[1]})",
                        "info"
                    )
                    broadcast_state()
                    return jsonify({"path_length": len(new_path)})
                else:
                    add_log(f"[手动重规划] {robot['name']} 重规划失败，无可达路径", "error")
    return jsonify({"error": "cannot replan"}), 400

@app.route('/api/shelves')
def get_shelves():
    shelves = []
    for row in range(WAREHOUSE_HEIGHT):
        for col in range(WAREHOUSE_WIDTH):
            if warehouse["grid"][row][col] == CellType.SHELF.value:
                shelves.append({"x": col, "y": row})
    return jsonify(shelves)

def _robot_status_summary():
    counts = {}
    for r in robots.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    parts = [f"{s}:{c}" for s, c in counts.items()]
    return " ".join(parts)

if __name__ == '__main__':
    start_simulation_thread()
    app.run(debug=False, host='127.0.0.1', port=5000, use_reloader=False, threaded=True)
