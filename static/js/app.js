const CELL_SIZE = 32;
const CELL_TYPES = { EMPTY: 0, SHELF: 1, WALL: 2, CHARGING: 3, DROPOFF: 4 };
const STATUS_LABELS = {
    idle: "空闲", moving: "移动中", picking: "取货中",
    delivering: "配送中", charging: "充电中"
};

let state = null;
let canvas, ctx;
let interpolation = {};
let lastUpdateTime = 0;
let selectedTarget = null;
let eventSource = null;
let lastVersion = -1;
let connectionStatus = 'disconnected';

function init() {
    canvas = document.getElementById('warehouse-canvas');
    ctx = canvas.getContext('2d');
    setupEventListeners();
    connectSSE();
    // Fallback polling in case SSE disconnects
    setInterval(fallbackPoll, 2000);
    requestAnimationFrame(renderLoop);
}

// --- SSE Real-time Connection ---

function connectSSE() {
    if (eventSource) {
        eventSource.close();
    }
    eventSource = new EventSource('/api/stream');
    eventSource.onmessage = function(event) {
        try {
            const newState = JSON.parse(event.data);
            applyState(newState);
            connectionStatus = 'connected';
            updateConnectionIndicator();
        } catch (e) {
            console.error('SSE parse error:', e);
        }
    };
    eventSource.onerror = function() {
        connectionStatus = 'reconnecting';
        updateConnectionIndicator();
        eventSource.close();
        // Reconnect after delay
        setTimeout(connectSSE, 1500);
    };
    eventSource.onopen = function() {
        connectionStatus = 'connected';
        updateConnectionIndicator();
    };
}

function fallbackPoll() {
    // Only poll if SSE is disconnected
    if (connectionStatus !== 'connected') {
        fetchState();
    }
}

async function fetchState() {
    try {
        const resp = await fetch('/api/state');
        if (resp.ok) {
            const newState = await resp.json();
            applyState(newState);
        }
    } catch (e) {
        // Silent fail, SSE will reconnect
    }
}

function applyState(newState) {
    const now = performance.now();
    // Only process if version is newer (avoid stale updates)
    if (newState.simulation && newState.simulation.version <= lastVersion) {
        return;
    }
    lastVersion = newState.simulation ? newState.simulation.version : lastVersion + 1;

    // Setup interpolation for smooth robot movement
    if (state && newState.robots) {
        for (const [rid, robot] of Object.entries(newState.robots)) {
            const prev = state.robots ? state.robots[rid] : null;
            if (prev && (prev.x !== robot.x || prev.y !== robot.y)) {
                interpolation[rid] = {
                    fromX: prev.x, fromY: prev.y,
                    toX: robot.x, toY: robot.y,
                    startTime: now, duration: 300
                };
            }
        }
    }
    // Merge warehouse grid only if present (SSE may omit for size)
    if (newState.warehouse && newState.warehouse.grid) {
        state = newState;
    } else if (state && newState.robots) {
        state.robots = newState.robots;
        state.tasks = newState.tasks;
        state.simulation = newState.simulation;
        state.logs = newState.logs;
    } else {
        state = newState;
    }
    lastUpdateTime = now;
    updateUI();
}

function updateConnectionIndicator() {
    const el = document.getElementById('connection-status');
    if (!el) return;
    switch (connectionStatus) {
        case 'connected':
            el.textContent = '● 已连接';
            el.className = 'conn-status connected';
            break;
        case 'reconnecting':
            el.textContent = '○ 重连中';
            el.className = 'conn-status reconnecting';
            break;
        default:
            el.textContent = '○ 未连接';
            el.className = 'conn-status disconnected';
    }
}

// --- Event Listeners ---

function setupEventListeners() {
    document.getElementById('btn-start').addEventListener('click', () => {
        fetch('/api/simulation/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
    });
    document.getElementById('btn-pause').addEventListener('click', () => {
        fetch('/api/simulation/pause', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
    });
    document.getElementById('btn-reset').addEventListener('click', () => {
        if (confirm('确定重置模拟？所有任务和状态将清空。')) {
            fetch('/api/simulation/reset', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}'
            });
        }
    });
    document.getElementById('speed-slider').addEventListener('input', (e) => {
        const speed = parseFloat(e.target.value);
        document.getElementById('speed-value').textContent = speed.toFixed(1);
        fetch('/api/simulation/speed', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ speed })
        });
    });
    document.getElementById('btn-create-task').addEventListener('click', createTask);
    document.getElementById('btn-batch-tasks').addEventListener('click', () => {
        fetch('/api/task/batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ count: 5 })
        });
    });
    canvas.addEventListener('click', handleCanvasClick);
}

function handleCanvasClick(e) {
    const rect = canvas.getBoundingClientRect();
    const x = Math.floor((e.clientX - rect.left) / CELL_SIZE);
    const y = Math.floor((e.clientY - rect.top) / CELL_SIZE);
    if (state && x >= 0 && x < state.warehouse.width && y >= 0 && y < state.warehouse.height) {
        document.getElementById('task-x').value = x;
        document.getElementById('task-y').value = y;
        selectedTarget = { x, y };
    }
}

function createTask() {
    const name = document.getElementById('task-name').value || `拣货-${Date.now() % 10000}`;
    const x = parseInt(document.getElementById('task-x').value);
    const y = parseInt(document.getElementById('task-y').value);
    const priority = parseInt(document.getElementById('task-priority').value);
    fetch('/api/task/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, target_x: x, target_y: y, priority })
    });
    document.getElementById('task-name').value = '';
}

// --- UI Updates ---

function updateUI() {
    if (!state) return;
    // Canvas size (only set if needed to avoid flicker)
    const cw = state.warehouse.width * CELL_SIZE;
    const ch = state.warehouse.height * CELL_SIZE;
    if (canvas.width !== cw) canvas.width = cw;
    if (canvas.height !== ch) canvas.height = ch;
    // Tick counter
    document.getElementById('tick-count').textContent = state.simulation.tick;
    // Status indicator
    const statusEl = document.getElementById('sim-status');
    if (state.simulation.running) {
        statusEl.textContent = '运行中';
        statusEl.className = 'sim-status running';
    } else {
        statusEl.textContent = state.simulation.tick > 0 ? '已暂停' : '已停止';
        statusEl.className = 'sim-status' + (state.simulation.tick > 0 ? ' paused' : '');
    }
    updateRobotList();
    updateTaskQueue();
    updateLogs();
}

function updateRobotList() {
    const container = document.getElementById('robot-list');
    let html = '';
    for (const robot of Object.values(state.robots)) {
        const batteryColor = robot.battery > 60 ? '#4CAF50' : robot.battery > 30 ? '#FF9800' : '#f44336';
        const waitInfo = robot.wait_ticks > 0 ? ` <span style="color:#FF9800;font-size:0.6rem">等待${robot.wait_ticks}步</span>` : '';
        html += `
        <div class="robot-card" style="border-left-color:${robot.color}">
            <div class="robot-header">
                <span class="robot-name" style="color:${robot.color}">${robot.name}</span>
                <span class="robot-status ${robot.status}">${STATUS_LABELS[robot.status] || robot.status}${waitInfo}</span>
            </div>
            <div class="robot-info">
                <span>位置:(${robot.x},${robot.y}) 路径:${robot.path ? robot.path.length : 0}步</span>
                <span>完成:${robot.tasks_completed}</span>
            </div>
            <div class="battery-bar">
                <div class="battery-fill" style="width:${robot.battery}%;background:${batteryColor}"></div>
            </div>
            ${robot.current_task ? `<button class="btn btn-secondary" style="font-size:0.65rem;padding:2px 6px;margin-top:3px" onclick="replanRobot('${robot.id}')">重规划路径</button>` : ''}
        </div>`;
    }
    container.innerHTML = html;
}

function updateTaskQueue() {
    const container = document.getElementById('task-queue');
    const tasksList = Object.values(state.tasks).sort((a, b) => {
        const statusOrder = { pending: 0, assigned: 1, in_progress: 2, completed: 3, cancelled: 4 };
        return (statusOrder[a.status] - statusOrder[b.status]) || (b.priority - a.priority);
    });
    const activeCount = tasksList.filter(t => t.status !== 'completed' && t.status !== 'cancelled').length;
    document.getElementById('task-count').textContent = activeCount;
    let html = '';
    for (const task of tasksList.slice(0, 40)) {
        const prioClass = task.priority >= 4 ? 'high' : task.priority >= 3 ? 'medium' : '';
        const robotName = task.assigned_robot && state.robots[task.assigned_robot]
            ? state.robots[task.assigned_robot].name : '';
        const elapsed = task.completed_tick ? `${task.completed_tick - task.created_tick}步` : '';
        html += `
        <div class="task-item ${task.status}">
            <div>
                <div class="task-name">${task.name}</div>
                <div class="task-meta">
                    目标:(${task.target_x},${task.target_y})
                    ${robotName ? ' → ' + robotName : ''}
                    ${elapsed ? ' | ' + elapsed : ''}
                </div>
            </div>
            <div style="display:flex;flex-direction:column;align-items:flex-end;gap:2px">
                <span class="task-priority ${prioClass}">P${task.priority}</span>
                ${task.status === 'pending' || task.status === 'assigned' ? `<button class="btn btn-danger" style="font-size:0.6rem;padding:1px 4px" onclick="cancelTask('${task.id}')">取消</button>` : ''}
            </div>
        </div>`;
    }
    container.innerHTML = html || '<div style="color:#666;font-size:0.8rem;text-align:center;padding:20px">暂无任务</div>';
}

function updateLogs() {
    const container = document.getElementById('log-container');
    const wasAtBottom = container.scrollTop >= container.scrollHeight - container.clientHeight - 40;
    let html = '';
    if (state.logs) {
        for (const log of state.logs) {
            html += `<div class="log-entry ${log.level}">` +
                `<span class="log-time">[T${log.tick}|${log.time}]</span>` +
                `<span class="log-msg">${log.message}</span></div>`;
        }
    }
    container.innerHTML = html;
    if (wasAtBottom) {
        container.scrollTop = container.scrollHeight;
    }
}

// --- Rendering ---

function renderLoop() {
    if (state) render();
    requestAnimationFrame(renderLoop);
}

function render() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    drawGrid();
    drawPaths();
    drawTrails();
    drawRobots();
    if (selectedTarget) {
        ctx.strokeStyle = '#FFEAA7';
        ctx.lineWidth = 2;
        ctx.setLineDash([4, 4]);
        ctx.strokeRect(selectedTarget.x * CELL_SIZE + 2, selectedTarget.y * CELL_SIZE + 2, CELL_SIZE - 4, CELL_SIZE - 4);
        ctx.setLineDash([]);
    }
}

function drawGrid() {
    const grid = state.warehouse.grid;
    if (!grid) return;
    for (let y = 0; y < state.warehouse.height; y++) {
        for (let x = 0; x < state.warehouse.width; x++) {
            const cell = grid[y][x];
            const px = x * CELL_SIZE;
            const py = y * CELL_SIZE;
            switch (cell) {
                case CELL_TYPES.EMPTY: ctx.fillStyle = '#0d1117'; break;
                case CELL_TYPES.WALL: ctx.fillStyle = '#3d3d3d'; break;
                case CELL_TYPES.SHELF: ctx.fillStyle = '#5D4037'; break;
                case CELL_TYPES.CHARGING: ctx.fillStyle = '#1B5E20'; break;
                case CELL_TYPES.DROPOFF: ctx.fillStyle = '#E65100'; break;
            }
            ctx.fillRect(px, py, CELL_SIZE, CELL_SIZE);
            ctx.strokeStyle = '#1a1a2e';
            ctx.lineWidth = 0.5;
            ctx.strokeRect(px, py, CELL_SIZE, CELL_SIZE);
            if (cell === CELL_TYPES.SHELF) {
                ctx.fillStyle = '#8D6E63';
                ctx.fillRect(px + 4, py + 4, CELL_SIZE - 8, 3);
                ctx.fillRect(px + 4, py + 12, CELL_SIZE - 8, 3);
                ctx.fillRect(px + 4, py + 20, CELL_SIZE - 8, 3);
            }
            if (cell === CELL_TYPES.CHARGING) {
                ctx.fillStyle = '#4CAF50';
                ctx.font = '14px sans-serif';
                ctx.textAlign = 'center';
                ctx.fillText('⚡', px + CELL_SIZE / 2, py + CELL_SIZE / 2 + 5);
            }
            if (cell === CELL_TYPES.DROPOFF) {
                ctx.fillStyle = '#FF9800';
                ctx.font = '14px sans-serif';
                ctx.textAlign = 'center';
                ctx.fillText('📦', px + CELL_SIZE / 2, py + CELL_SIZE / 2 + 5);
            }
        }
    }
}

function drawPaths() {
    for (const robot of Object.values(state.robots)) {
        if (robot.path && robot.path.length > 0) {
            ctx.strokeStyle = robot.color + '55';
            ctx.lineWidth = 2;
            ctx.setLineDash([4, 4]);
            ctx.beginPath();
            const startX = robot.x * CELL_SIZE + CELL_SIZE / 2;
            const startY = robot.y * CELL_SIZE + CELL_SIZE / 2;
            ctx.moveTo(startX, startY);
            for (const [px, py] of robot.path) {
                ctx.lineTo(px * CELL_SIZE + CELL_SIZE / 2, py * CELL_SIZE + CELL_SIZE / 2);
            }
            ctx.stroke();
            ctx.setLineDash([]);
            // Destination marker
            const dest = robot.path[robot.path.length - 1];
            ctx.fillStyle = robot.color + '88';
            ctx.beginPath();
            ctx.arc(dest[0] * CELL_SIZE + CELL_SIZE / 2, dest[1] * CELL_SIZE + CELL_SIZE / 2, 6, 0, Math.PI * 2);
            ctx.fill();
        }
    }
}

function drawTrails() {
    for (const robot of Object.values(state.robots)) {
        if (robot.trail && robot.trail.length > 1) {
            for (let i = 0; i < robot.trail.length; i++) {
                const alpha = (i / robot.trail.length) * 0.4;
                ctx.fillStyle = robot.color + Math.floor(alpha * 255).toString(16).padStart(2, '0');
                const t = robot.trail[i];
                ctx.beginPath();
                ctx.arc(t.x * CELL_SIZE + CELL_SIZE / 2, t.y * CELL_SIZE + CELL_SIZE / 2, 3, 0, Math.PI * 2);
                ctx.fill();
            }
        }
    }
}

function drawRobots() {
    const now = performance.now();
    for (const robot of Object.values(state.robots)) {
        let drawX = robot.x;
        let drawY = robot.y;
        if (interpolation[robot.id]) {
            const interp = interpolation[robot.id];
            const elapsed = now - interp.startTime;
            const t = Math.min(1, elapsed / interp.duration);
            const easeT = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
            drawX = interp.fromX + (interp.toX - interp.fromX) * easeT;
            drawY = interp.fromY + (interp.toY - interp.fromY) * easeT;
            if (t >= 1) delete interpolation[robot.id];
        }
        const px = drawX * CELL_SIZE + CELL_SIZE / 2;
        const py = drawY * CELL_SIZE + CELL_SIZE / 2;
        // Glow
        const gradient = ctx.createRadialGradient(px, py, 0, px, py, CELL_SIZE * 0.6);
        gradient.addColorStop(0, robot.color + '44');
        gradient.addColorStop(1, 'transparent');
        ctx.fillStyle = gradient;
        ctx.fillRect(px - CELL_SIZE * 0.6, py - CELL_SIZE * 0.6, CELL_SIZE * 1.2, CELL_SIZE * 1.2);
        // Body
        ctx.fillStyle = robot.color;
        ctx.beginPath();
        ctx.arc(px, py, CELL_SIZE * 0.35, 0, Math.PI * 2);
        ctx.fill();
        // Border
        ctx.strokeStyle = '#fff';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(px, py, CELL_SIZE * 0.35, 0, Math.PI * 2);
        ctx.stroke();
        // Label
        ctx.fillStyle = '#fff';
        ctx.font = 'bold 10px sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(robot.name[0], px, py);
        // Moving pulse
        if (robot.status === 'moving' || robot.status === 'delivering') {
            const pulse = Math.sin(now / 200) * 0.5 + 0.5;
            ctx.strokeStyle = robot.color;
            ctx.lineWidth = 1;
            ctx.globalAlpha = pulse * 0.5;
            ctx.beginPath();
            ctx.arc(px, py, CELL_SIZE * 0.45, 0, Math.PI * 2);
            ctx.stroke();
            ctx.globalAlpha = 1;
        }
        // Waiting indicator (red ring)
        if (robot.wait_ticks > 0) {
            ctx.strokeStyle = '#FF5252';
            ctx.lineWidth = 2;
            ctx.setLineDash([3, 3]);
            ctx.beginPath();
            ctx.arc(px, py, CELL_SIZE * 0.48, 0, Math.PI * 2);
            ctx.stroke();
            ctx.setLineDash([]);
        }
    }
}

function replanRobot(robotId) {
    fetch(`/api/robot/${robotId}/replan`, { method: 'POST' });
}

function cancelTask(taskId) {
    fetch(`/api/task/${taskId}/cancel`, { method: 'POST' });
}

document.addEventListener('DOMContentLoaded', init);
