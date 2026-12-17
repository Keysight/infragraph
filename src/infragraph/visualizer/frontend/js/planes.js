// TEMP(planes): multiplanar fabrics.
//
// The generator (Visualizer in visualize.py) tags every device instance that
// sits in one plane with `plane`, lays the planes out as separate columns and
// colours each link by its plane. This file adds what the canvas itself needs:
// a labelled frame behind every plane and a bar of chips to hide/show planes.
// Views without planes are untouched.

var hiddenPlanes = new Set();          // planes switched off with the chips; kept across views
var PLANE_FRAME_PADDING = 70;          // canvas units around the nodes of a plane
var PLANE_FALLBACK_COLORS = ['#2f7de1', '#e8590c', '#2f9e44', '#9c36b5',
                             '#0c8599', '#d6336c', '#868e96', '#e0a800'];

function planeColor(plane) {
    var base = (typeof GRAPH_DATA !== 'undefined') ? GRAPH_DATA['infrastructure.json'] : null;
    var colors = base && base.planeColors;
    if (colors && colors[String(plane)]) return colors[String(plane)];
    return PLANE_FALLBACK_COLORS[plane % PLANE_FALLBACK_COLORS.length];
}

function planeRgba(plane, alpha) {
    var rgb = hexToRgb(planeColor(plane));
    return rgb ? 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',' + alpha + ')' : planeColor(plane);
}

// plane -> [node ids], for the nodes of a dataset that sit in one plane
function planeMembers(data) {
    var members = new Map();
    data.nodes.forEach(function (n) {
        if (typeof n.plane !== 'number') return;
        if (!members.has(n.plane)) members.set(n.plane, []);
        members.get(n.plane).push(n.id);
    });
    return members;
}

function sortedPlanes(members) {
    return Array.from(members.keys()).sort(function (a, b) { return a - b; });
}

// Called by render() in app.js for every network it creates.
function initPlanes(network, data) {
    var members = planeMembers(data);
    renderPlaneBar(network, data, members);
    if (!members.size) return;

    applyPlaneVisibility(network, data);

    // Rack views mix the planes in one row, so frames would overlap there.
    if (data.rackView) return;
    network.on('beforeDrawing', function (ctx) { drawPlaneFrames(ctx, network, members); });
    network.redraw();
}

function drawPlaneFrames(ctx, network, members) {
    var scale = network.getScale() || 1;
    var fontSize = Math.max(26, 15 / scale);      // never smaller than ~15px on screen
    sortedPlanes(members).forEach(function (plane) {
        if (hiddenPlanes.has(plane)) return;
        var pos = network.getPositions(members.get(plane));
        var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        Object.keys(pos).forEach(function (id) {
            minX = Math.min(minX, pos[id].x); maxX = Math.max(maxX, pos[id].x);
            minY = Math.min(minY, pos[id].y); maxY = Math.max(maxY, pos[id].y);
        });
        if (minX === Infinity) return;
        var x = minX - PLANE_FRAME_PADDING, y = minY - PLANE_FRAME_PADDING;
        var w = maxX - minX + 2 * PLANE_FRAME_PADDING, h = maxY - minY + 2 * PLANE_FRAME_PADDING;

        ctx.save();
        ctx.fillStyle = planeRgba(plane, 0.07);
        ctx.strokeStyle = planeRgba(plane, 0.75);
        ctx.lineWidth = Math.max(2, 1.5 / scale);
        ctx.fillRect(x, y, w, h);
        ctx.strokeRect(x, y, w, h);
        ctx.fillStyle = planeColor(plane);
        ctx.font = '600 ' + fontSize + 'px "Segoe UI", system-ui, sans-serif';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'bottom';
        ctx.fillText('Plane ' + plane, x, y - fontSize * 0.3);
        ctx.restore();
    });
}

// Hides the nodes and links of the planes switched off with the chips.
function applyPlaneVisibility(network, data) {
    var nodeUpdates = [], edgeUpdates = [];
    data.nodes.forEach(function (n) {
        if (typeof n.plane === 'number') nodeUpdates.push({ id: n.id, hidden: hiddenPlanes.has(n.plane) });
    });
    data.edges.forEach(function (e) {
        if (typeof e.plane === 'number' && e.id !== undefined) {
            edgeUpdates.push({ id: e.id, hidden: hiddenPlanes.has(e.plane) });
        }
    });
    network.body.data.nodes.update(nodeUpdates);
    network.body.data.edges.update(edgeUpdates);
    network.redraw();
}

function renderPlaneBar(network, data, members) {
    var bar = document.getElementById('planeBar');
    if (!bar) return;
    bar.innerHTML = '';
    bar.style.display = members.size ? 'flex' : 'none';
    if (!members.size) return;

    var title = document.createElement('span');
    title.className = 'plane-bar-title';
    title.textContent = 'Planes';
    bar.appendChild(title);

    function addButton(label, pressed, tooltip, onClick, color) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'plane-chip';
        btn.title = tooltip;
        btn.setAttribute('aria-pressed', pressed ? 'true' : 'false');
        if (color) {
            var dot = document.createElement('span');
            dot.className = 'plane-dot';
            dot.style.background = color;
            btn.appendChild(dot);
        }
        btn.appendChild(document.createTextNode(label));
        btn.addEventListener('click', onClick);
        bar.appendChild(btn);
    }

    var planes = sortedPlanes(members);
    planes.forEach(function (plane) {
        addButton('Plane ' + plane, !hiddenPlanes.has(plane),
            'Show or hide plane ' + plane + ' (' + members.get(plane).length + ' switches)',
            function () {
                if (hiddenPlanes.has(plane)) hiddenPlanes.delete(plane); else hiddenPlanes.add(plane);
                renderPlaneBar(network, data, members);
                applyPlaneVisibility(network, data);
            }, planeColor(plane));
    });
    if (planes.length > 1) {
        addButton('All', hiddenPlanes.size === 0, 'Show every plane', function () {
            hiddenPlanes.clear();
            renderPlaneBar(network, data, members);
            applyPlaneVisibility(network, data);
        });
    }
}
