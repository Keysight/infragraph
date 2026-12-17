import os
import re
import shutil
from collections import deque
import sys
import yaml
import json
from json import JSONDecodeError
from yaml import YAMLError
from infragraph import Infrastructure, Annotation
from infragraph.infragraph_service import InfraGraphService

class Visualizer:
    """Builds vis.js-ready view JSON for an infrastructure graph and writes
    a static visualization bundle to disk."""

    # metadata
    NODE_STYLES = {
        "switch_dev":  {"shape": "image", "image": "svg_images/switch_dev.svg", "size": 20},
        "switch":      {"shape": "image", "image": "svg_images/switch.svg",     "size": 12},
        "server":      {"shape": "image", "image": "svg_images/server.svg",     "size": 22},
        "host":        {"shape": "image", "image": "svg_images/device.svg",     "size": 22},
        "dgx":         {"shape": "box",   "size": 30, "color": "#9b59b6"},
        "cpu":         {"shape": "image", "image": "svg_images/cpu.svg",        "size": 32},
        "xpu":         {"shape": "image", "image": "svg_images/xpu.svg",        "size": 18},
        "nic":         {"shape": "image", "image": "svg_images/nic.svg",        "size": 18},
        "memory":      {"shape": "image", "image": "svg_images/memory.svg",     "size": 18},
        "port":        {"shape": "image", "image": "svg_images/port.svg",       "size": 12},
        "pcie_slot":   {"shape": "image", "image": "svg_images/pcie_slot.svg",  "size":  12},
        "device":      {"shape": "image", "image": "svg_images/device.svg",     "size": 25},
        "custom":      {"shape": "dot",   "color": "#7f8c8d",                   "size": 22},
        "pci_bridge":  {"shape": "image", "image": "svg_images/pcie_bridge.svg", "size": 12},
        "root_bridge": {"shape": "image", "image": "svg_images/pcie_bridge.svg", "size": 12},
        "pci_device":  {"shape": "image", "image": "svg_images/pcie_slot.svg",  "size":  5},
    }

    LINK_COLORS = {
        "pcie": "#9F7D7D", "nvlink": "#6D6A7D", "xpu_fabric": "#528578",
        "cpu_fabric": "#819EBD", "fabric": "#5395DC", "ic": "#B27C5A",
        "serdes": "#72928C", "electrical": "#C3554F", "internal_binding": "#888888",
    }

    # TEMP(planes): colours of the planes of a multiplanar fabric, by plane index.
    PLANE_COLORS = ["#2f7de1", "#e8590c", "#2f9e44", "#9c36b5",
                    "#0c8599", "#d6336c", "#868e96", "#e0a800"]
    _PLANE_IN_NAME = re.compile(r"(?:^|_)plane_(\d+)(?:_|$)")

    def _plane_color(self, plane):
        return self.PLANE_COLORS[plane % len(self.PLANE_COLORS)]

    def _instance_planes(self):
        """TEMP(planes): plane of every device instance that sits in exactly one plane.

        A device instance is in a plane when all of its graph nodes carry the same
        ``plane`` annotation, or else when its instance name contains ``plane_<n>``.
        Hosts of a multiplanar fabric have ports in every plane, so they get none.
        Returns:
            dict "<instance>_<index>" -> int"""
        G = self.service.get_networkx_graph()
        seen, total = {}, {}
        for node_id, attrs in G.nodes(data=True):
            parts = node_id.split(".")
            if len(parts) < 2:
                continue
            key = f"{parts[0]}_{parts[1]}"
            total[key] = total.get(key, 0) + 1
            if attrs.get("plane") is not None:
                seen.setdefault(key, []).append(str(attrs["plane"]))
        planes = {}
        for key, values in seen.items():
            if len(values) == total[key] and len(set(values)) == 1 and values[0].lstrip("-").isdigit():
                planes[key] = int(values[0])
        for instance in self.service.infrastructure.instances:
            match = self._PLANE_IN_NAME.search(instance.name)
            if match:
                for idx in range(instance.count):
                    planes.setdefault(f"{instance.name}_{idx}", int(match.group(1)))
        return planes

    def _device_roles_from_annotations(self):
        """Host and switch device names, from the ``device_type`` node annotation
        (``host`` / ``switch``) of the instances of each device.
        Returns:
            (host device names, switch device names)"""
        device_of = {i.name: i.device for i in self.service.infrastructure.instances}
        hosts, switches = [], []
        for node_id, attrs in self.service.get_networkx_graph().nodes(data=True):
            device = device_of.get(node_id.split(".")[0])
            role = attrs.get("device_type")
            if device is None or role not in ("host", "switch"):
                continue
            names = hosts if role == "host" else switches
            if device not in names:
                names.append(device)
        return hosts, switches

    def __init__(self, service=None, output="./viz", hosts=(), switches=()):
        """
        entry point to visualizer
        Params:
            infrastructure: Infrastructure object
            annotations: Optional Annotation object/dict/str applied to the graph.
            output: Output directory path
            hosts: Host names
            switches: Switch names
        """
        self.service = service
        self.output = output
        self.host_names = self._split_names(hosts)
        self.switch_names = self._split_names(switches)
        self.all_device_names = set()
        self.output_dir = None
        # Without --hosts/--switches, take the roles from the device_type annotations.
        if not self.host_names and not self.switch_names:
            self.host_names, self.switch_names = self._device_roles_from_annotations()

        print(f"Infrastructure: {self.service.infrastructure.name}")
        print(f"  Devices: {list(self.service._device_data.keys())}")
        print(f"  Instances: {[(i.name, i.count) for i in self.service.infrastructure.instances]}")
        print(f"  Host devices: {self.host_names}")
        print(f"  Switch devices: {self.switch_names}")
        graph_attrs = self.service.get_networkx_graph().graph
        if graph_attrs:
            print(f"  Graph annotations: {graph_attrs}")


        # Generate all views
        print(f"\nGenerating graph data:")
        all_views = {}
        self.all_device_names = set(self.service._device_data.keys())

        #infrastructure view
        infra_json = self._generate_instance_json()
        all_views["infrastructure.json"] = infra_json
        print(f"  Generated: infrastructure.json ({len(infra_json['nodes'])} nodes, {len(infra_json['edges'])} edges)")

        # compressed infrastructure views (large fabrics only), chosen with the UI slider
        for name, view in self._generate_compressed_views(infra_json).items():
            all_views[name] = view
            print(f"  Generated: {name} ({len(view['nodes'])} nodes, {len(view['edges'])} edges; "
                  f"×{view['ratio']}{', default' if view['default'] else ''})")

        #device view
        for device_name, device_data in self.service._device_data.items():
            dev_json = self._generate_component_json(device_name, device_data)
            all_views[f"{device_name}.json"] = dev_json
            print(f"  Generated: {device_name}.json ({len(dev_json['nodes'])} nodes, {len(dev_json['edges'])} edges)")

        self.output_dir = os.path.abspath(self.output)
        os.makedirs(self.output_dir, exist_ok=True)
        self._copy_frontend()

        # Write graph_data.js
        js_path = os.path.join(self.output_dir, "js", "graph_data.js")
        with open(js_path, "w") as f:
            f.write("// Auto-generated\nconst GRAPH_DATA = ")
            json.dump(all_views, f, indent=2)
            f.write(";\n")
        print(f"  Generated: js/graph_data.js ({len(all_views)} views embedded)")
        print(f"\nVisualization ready at: {self.output_dir}/index.html")

    # helper functions
    def _get_link_color(self, link_name):
        """set the color of the links according to their names"""
        for key, color in self.LINK_COLORS.items():
            if key in link_name.lower():
                return color
        return "#CCCCCC"

    def _get_style(self, key):
        """svg images for nodes or custom"""
        return self.NODE_STYLES.get(key, self.NODE_STYLES["custom"])

    @staticmethod
    def _collapse_parallel_edges(edges):
        """Collapse parallel edges between same node pair into xN labels."""
        grouped = {}
        for e in edges:
            key = (min(e["from"], e["to"]), max(e["from"], e["to"]), e.get("link", ""))     #undirected edges
            if key not in grouped:
                grouped[key] = {"edge": e.copy(), "count": 0}
            grouped[key]["count"] += 1

        result = []
        for key, val in grouped.items():
            e = val["edge"]
            count = val["count"]
            e["label"] = f"×{count} {e.get('link', '')}" if count > 1 else e.get("link","")
            e["width"] = min(1 + count, 6) if count > 1 else 1
            e["count"] = count
            result.append(e)
        return result

    @staticmethod
    def _map_to_parent(node_id):
        """Map a composed device sub-component to its parent device node.
        e.g., 'cx5_100gbe.0.pcie_endpoint.0' → 'cx5_100gbe.0'"""
        parts = node_id.split(".")
        if len(parts) >= 2:
            parent = parts[0] + "." + parts[1]
        return parent

    @staticmethod
    def _split_names(names):
        """split at comma
        Params:
                names: input names of hosts and switches"""
        if isinstance(names, str):
            names = (names,)
        result = []
        for name in (names or ()):
            for part in name.split(","):
                part = part.strip()
                if part:
                    result.append(part)
        return result

    def _extra_attrs_text(self, attrs, exclude=()):
        """Format annotation attributes (i.e. everything but the immutable,
        already-shown ones) for a hover tooltip."""
        immutable = self.service._IMMUTABLE_ATTRIBUTES
        lines = [
            f"{k}: {v}" for k, v in attrs.items()
            if k not in immutable and k not in exclude
        ]
        return "\n".join(lines)

    # Layout constants for the precomputed infrastructure view (canvas units).
    LAYOUT_NODE_SPACING = 120
    LAYOUT_GROUP_SPACING = 320   # compressed views: bigger (and wide switch) icons, longer labels
    LAYOUT_MIN_LEVEL_SEP = 150
    LAYOUT_MAX_LEVEL_SEP = 1000
    LAYOUT_ASPECT = 4.0   # target width / height of the whole drawing

    # A compressed infrastructure view is generated when the fabric has more
    # hosts than this; smaller fabrics are readable as they are.
    COMPRESS_MIN_HOSTS = 128

    @staticmethod
    def _leaf_ids(nodes, group_of):
        """Ids of the nodes that form the bottom of the hierarchy: the hosts, or
        without a --hosts hint the largest instance group."""
        leaves = [n["id"] for n in nodes if n["type"] == "host"]
        if leaves:
            return leaves
        counts = {}
        for n in nodes:
            counts[group_of[n["id"]]] = counts.get(group_of[n["id"]], 0) + 1
        largest = max(counts, key=counts.get) if counts else None
        return [n["id"] for n in nodes if group_of[n["id"]] == largest]

    def _compute_levels(self, nodes, edges, group_of):
        """Hierarchy level of every node: BFS distance from the leaves.
        Returns:
            (level dict id -> int, adjacency dict id -> set of neighbour ids)"""
        adj = {n["id"]: set() for n in nodes}
        for e in edges:
            if e["from"] in adj and e["to"] in adj:
                adj[e["from"]].add(e["to"])
                adj[e["to"]].add(e["from"])

        roots = self._leaf_ids(nodes, group_of)
        level = {r: 0 for r in roots}
        queue = deque(roots)
        while queue:
            cur = queue.popleft()
            for nb in adj[cur]:
                if nb not in level:
                    level[nb] = level[cur] + 1
                    queue.append(nb)
        for n in nodes:                       # disconnected nodes go to the bottom row
            level.setdefault(n["id"], 0)
        return level, adj

    def _compress_view(self, nodes, edges, group_of, base_labels, tag, coarse=False):
        """Merge equivalent nodes of a view into group nodes.

        Two nodes are merged when they belong to the same instance group, sit at
        the same level and attach to the same set of neighbours one level up
        (e.g. the servers behind one leaf switch, or the leaf switches of one
        pod that share the same spines). Top-level nodes, which have nothing
        above them, are grouped by the groups they attach to below. With
        coarse=True everything in the same instance group and level is merged
        into a single node instead. Edges are remapped onto the group nodes and
        parallel ones merged into one edge labelled with the total link count.

        The input may itself be a compressed view: group nodes carry a
        "members" list of original instance ids, which is flattened into the
        new groups so tooltips and search keep working.
        Params:
            nodes, edges: view lists (layout keys are ignored).
            group_of: dict id -> instance name.
            base_labels: dict original instance id -> label.
            tag: string making the new group ids unique across levels.
            coarse: merge per instance group and level instead of by connectivity.
        Returns:
            (nodes, edges, group_of) for the compressed view."""
        level, adj = self._compute_levels(nodes, edges, group_of)
        by_id = {n["id"]: n for n in nodes}
        order = {n["id"]: i for i, n in enumerate(nodes)}
        assign = {}          # node id -> group node id
        groups = []          # (group node id, [node ids])

        for lv in sorted(set(level.values())):
            buckets = {}
            for n in nodes:
                nid = n["id"]
                if level[nid] != lv:
                    continue
                if coarse:
                    key = (group_of[nid],)
                else:
                    up = frozenset(m for m in adj[nid] if level[m] > lv)
                    if up:
                        key = (group_of[nid], "up", up)
                    else:
                        key = (group_of[nid], "down",
                               frozenset(assign.get(m, m) for m in adj[nid] if level[m] < lv))
                buckets.setdefault(key, []).append(nid)
            for key, ids in buckets.items():
                if len(ids) < 2:
                    continue
                ids.sort(key=order.get)
                gid = f"{key[0]}_{tag}g{len(groups)}"
                for m in ids:
                    assign[m] = gid
                groups.append((gid, ids))

        def members_of(n):
            return n.get("members", [n["id"]])

        out_nodes, new_group_of, sort_key = [], {}, {}
        for n in nodes:
            if n["id"] not in assign:
                out_nodes.append(dict(n))
                new_group_of[n["id"]] = group_of[n["id"]]
                sort_key[n["id"]] = order[n["id"]]
        for gid, ids in groups:
            sort_key[gid] = min(order[i] for i in ids)
            first = by_id[ids[0]]
            grp = group_of[ids[0]]
            members = [m for nid in ids for m in members_of(by_id[nid])]
            idxs = sorted(int(m.rsplit("_", 1)[1]) for m in members)
            contiguous = idxs == list(range(idxs[0], idxs[0] + len(idxs)))
            label = f"{grp}[{idxs[0]}..{idxs[-1]}]" if contiguous else f"{grp} ×{len(members)}"
            shown = ", ".join(base_labels.get(m, m) for m in members[:12])
            if len(members) > 12:
                shown += f", … +{len(members) - 12} more"
            # What kind of thing this group is, derived from the data rather than
            # assumed: a bottom-tier group whose members all uplink to exactly one
            # switch is a rack, and several such racks merged is a pod. Groups on
            # higher tiers are neither, so they stay plain groups.
            kind, uplink, rack_count = "group", None, 0
            if level[ids[0]] == 0:
                uplinks = set()
                for nid in ids:
                    for m in adj[nid]:
                        if level[m] > level[nid]:
                            uplinks.update(members_of(by_id[m]))
                rack_count = len(uplinks)
                if rack_count == 1:
                    kind = "rack"
                    uplink = base_labels.get(next(iter(uplinks)))
                elif rack_count > 1:
                    kind = "pod"

            if kind == "rack":
                title = (f"Rack: {len(members)} × {grp}\nUplink: {uplink}"
                         f"\nDevice: {first['device']}\nMembers: {shown}")
            elif kind == "pod":
                title = (f"Pod: {len(members)} × {grp} across {rack_count} racks"
                         f"\nDevice: {first['device']}\nMembers: {shown}")
            else:
                title = (f"Group: {len(members)} × {grp}\nDevice: {first['device']}"
                         f"\nType: {first['type']}\nMembers: {shown}")

            node = dict(first)
            node.update({
                "id": gid,
                "label": label,
                "title": title,
                "size": min(int(first.get("size", 16) * 1.4), 60),
                "members": members,
                "kind": kind,
                "rackCount": rack_count,
            })
            out_nodes.append(node)
            new_group_of[gid] = grp
        # keep the leaf ordering of the original view so the layout stays comparable
        out_nodes.sort(key=lambda n: sort_key[n["id"]])

        merged = {}
        for e in edges:
            a = assign.get(e["from"], e["from"])
            b = assign.get(e["to"], e["to"])
            if a == b:
                continue                       # internal to a group
            key = (min(a, b), max(a, b), e["link"])
            if key not in merged:
                merged[key] = dict(e, **{"from": a, "to": b, "count": 0, "_merged": 0})
            merged[key]["count"] += e.get("count", 1)
            merged[key]["_merged"] += 1
        out_edges = []
        for e in merged.values():
            n_merged = e.pop("_merged")
            if n_merged > 1:
                e["label"] = f"×{e['count']} {e['link']}"
                e["width"] = min(1 + e["count"], 6)
                e["title"] = f"{e['title'].splitlines()[0]}\n×{e['count']} links merged"
            out_edges.append(e)

        return out_nodes, out_edges, new_group_of

    def _generate_compressed_views(self, infra_json):
        """Ladder of increasingly compressed variants of the infrastructure view.

        Level 1 merges nodes with identical connectivity; each further level
        applies the same rule to the previous result (groups whose groups are
        equivalent merge again) until nothing changes. A final level collapses
        every instance group and tier into a single node. The frontend exposes
        the ladder as a compression slider.
        Returns:
            dict "infrastructure_compressed_<k>.json" -> view JSON, empty when
            the fabric has <= COMPRESS_MIN_HOSTS hosts."""
        nodes = [{k: v for k, v in n.items() if k not in ("x", "y", "level")} for n in infra_json["nodes"]]
        edges = infra_json["edges"]
        group_of = self._instance_group_of
        host_count = len(self._leaf_ids(nodes, group_of))
        if host_count <= self.COMPRESS_MIN_HOSTS:
            return {}
        base_labels = {n["id"]: n["label"] for n in nodes}
        total = len(nodes)

        ladder = []
        cur_nodes, cur_edges, cur_group_of = nodes, edges, group_of
        while True:
            c_nodes, c_edges, c_group_of = self._compress_view(
                cur_nodes, cur_edges, cur_group_of, base_labels, tag=f"L{len(ladder) + 1}")
            if len(c_nodes) >= len(cur_nodes):
                break
            ladder.append((c_nodes, c_edges, c_group_of))
            cur_nodes, cur_edges, cur_group_of = c_nodes, c_edges, c_group_of
        # Default rung shown when the toggle is switched on: one step past plain
        # connectivity merging, which keeps the tiers recognisable.
        default_level = min(2, len(ladder))

        t_nodes, t_edges, t_group_of = self._compress_view(
            nodes, edges, group_of, base_labels, tag="T", coarse=True)
        if len(t_nodes) < len(cur_nodes):
            ladder.append((t_nodes, t_edges, t_group_of))
        if not ladder:
            return {}

        views = {}
        for k, (c_nodes, c_edges, c_group_of) in enumerate(ladder, start=1):
            layout = self._compute_layout(c_nodes, c_edges, c_group_of, spacing=self.LAYOUT_GROUP_SPACING)
            for n in c_nodes:
                n.update(layout[n["id"]])
            views[f"infrastructure_compressed_{k}.json"] = {
                "nodes": c_nodes, "edges": c_edges,
                "hostCount": host_count, "level": k, "levels": len(ladder),
                "ratio": round(total / len(c_nodes), 1),
                "default": k == max(default_level, 1),
            }
            # TEMP(planes)
            for key in ("planes", "planeColors"):
                if key in infra_json:
                    views[f"infrastructure_compressed_{k}.json"][key] = infra_json[key]
        return views

    def _compute_layout(self, nodes, edges, group_of, spacing=None):
        """Assign a hierarchy level and x/y position to every instance node so
        the browser can draw the graph without running a layout engine.

        Levels are BFS distance from the hosts (or, without a --hosts hint, from
        the largest instance group). Within a level nodes are ordered by the mean
        position of their neighbours one level down (barycenter heuristic), then
        pushed apart to respect the node spacing. Level 0 sits at y = 0 and
        higher levels go up (negative y), matching the DU hierarchical view.
        Params:
            nodes: list of node dicts (need "id" and "type").
            edges: list of edge dicts (need "from" and "to").
            group_of: dict id -> instance name.
        Returns:
            dict id -> {"level": int, "x": int, "y": int}"""
        level, adj = self._compute_levels(nodes, edges, group_of)
        order = {n["id"]: i for i, n in enumerate(nodes)}
        spacing = spacing or self.LAYOUT_NODE_SPACING
        by_level = {}
        for nid, lv in level.items():
            by_level.setdefault(lv, []).append(nid)

        # TEMP(planes): planes are drawn as separate columns.
        plane_of = {n["id"]: n["plane"] for n in nodes if n.get("plane") is not None}
        if plane_of:
            x = self._plane_layout_x(level, adj, order, plane_of, spacing)
            xs = list(x.values())
            n_levels = max(len(by_level) - 1, 1)
            level_sep = int(min(max((max(xs) - min(xs)) / (self.LAYOUT_ASPECT * n_levels),
                                    self.LAYOUT_MIN_LEVEL_SEP), self.LAYOUT_MAX_LEVEL_SEP))
            return {nid: {"level": level[nid], "x": int(round(x[nid])), "y": -level[nid] * level_sep}
                    for nid in level}

        x = {}
        for lv in sorted(by_level):
            ids = by_level[lv]
            if lv == 0:
                ids.sort(key=order.get)
                bary = {nid: (i - (len(ids) - 1) / 2.0) * spacing for i, nid in enumerate(ids)}
            else:
                bary = {}
                for nid in ids:
                    below = [x[m] for m in adj[nid] if level[m] < lv and m in x]
                    bary[nid] = sum(below) / len(below) if below else 0.0
                ids.sort(key=lambda nid: (bary[nid], order[nid]))
            # push overlapping nodes apart, then re-centre on the barycenter mean
            pos = []
            for nid in ids:
                px = bary[nid]
                if pos and px < pos[-1] + spacing:
                    px = pos[-1] + spacing
                pos.append(px)
            shift = (sum(bary.values()) / len(ids)) - (sum(pos) / len(pos))
            for nid, px in zip(ids, pos):
                x[nid] = px + shift

        widest = max(len(ids) for ids in by_level.values())
        width = max(widest - 1, 1) * spacing
        n_levels = max(len(by_level) - 1, 1)
        level_sep = int(min(max(width / (self.LAYOUT_ASPECT * n_levels), self.LAYOUT_MIN_LEVEL_SEP),
                            self.LAYOUT_MAX_LEVEL_SEP))

        return {nid: {"level": level[nid], "x": int(round(x[nid])), "y": -level[nid] * level_sep}
                for nid in level}

    LAYOUT_PLANE_GAP = 2.0   # TEMP(planes): empty space between plane columns, in node spacings

    def _plane_layout_x(self, level, adj, order, plane_of, spacing):
        """TEMP(planes): x position of every node when the view has planes.

        Every plane is a column: its nodes are laid out level by level, each
        level centred on the column and ordered by the mean position of its
        neighbours one level down inside the same plane. Columns stand side by
        side in plane order. Nodes outside any plane (the shared hosts) are
        spread over the full width, each level centred under the columns. When
        the shared rows are wider than the columns, the columns are spread out
        to cover them.
        Returns:
            dict id -> float"""
        def row_positions(ids, bary):
            """Order ids by barycenter and space them evenly around 0."""
            ids = sorted(ids, key=lambda nid: (bary.get(nid, 0.0), order[nid]))
            return {nid: (i - (len(ids) - 1) / 2.0) * spacing for i, nid in enumerate(ids)}

        # Column-local positions.
        local, width = {}, {}
        planes = sorted(set(plane_of.values()))
        for plane in planes:
            rows = {}
            for nid, p in plane_of.items():
                if p == plane:
                    rows.setdefault(level[nid], []).append(nid)
            for lv in sorted(rows):
                bary = {}
                for nid in rows[lv]:
                    below = [local[m] for m in adj[nid] if m in local and plane_of.get(m) == plane and level[m] < lv]
                    bary[nid] = sum(below) / len(below) if below else 0.0
                local.update(row_positions(rows[lv], bary))
            width[plane] = (max(len(r) for r in rows.values()) - 1) * spacing

        # Shared rows (level 0 keeps the instance order, like the plain layout).
        shared_rows = {}
        for nid in level:
            if nid not in plane_of:
                shared_rows.setdefault(level[nid], []).append(nid)
        shared_width = max([(len(r) - 1) * spacing for r in shared_rows.values()], default=0)

        # Column centres, left to right, centred on 0.
        gap = self.LAYOUT_PLANE_GAP * spacing
        total = sum(width.values()) + gap * (len(planes) - 1)
        stretch = max(shared_width / total, 1.0) if total > 0 and len(planes) > 1 else 1.0
        centre, cursor = {}, -total / 2.0
        for plane in planes:
            centre[plane] = (cursor + width[plane] / 2.0) * stretch
            cursor += width[plane] + gap

        x = {nid: centre[plane_of[nid]] + local[nid] for nid in plane_of}
        for lv in sorted(shared_rows):
            ids = shared_rows[lv]
            if lv == 0:
                x.update(row_positions(ids, {nid: order[nid] for nid in ids}))
            else:
                bary = {}
                for nid in ids:
                    below = [x[m] for m in adj[nid] if m in x and level[m] < lv]
                    bary[nid] = sum(below) / len(below) if below else 0.0
                x.update(row_positions(ids, bary))
        return x

    def _generate_component_json(self, device_name, device_data):
        """Generate a device component view JSON from a DeviceData object.
        Params:
            device_name (str): Name of the device (e.g., "dgx_a100").
            device_data (DeviceData): Object with .nodes, .edges, .components attributes.
        Returns:
            dict: vis.js-ready JSON with "nodes" and "edges" keys."""
        comp_descriptions = {}
        for device in self.service.infrastructure.devices:
            if device.name == device_name:
                for comp in device.components:
                    comp_descriptions[comp.name] = comp.description
                break

        # Annotation attributes live on the real graph nodes/edges, which are
        # qualified with an instance prefix (e.g. "dgx_h100.0.xpu.0"). This view
        # is shared across all instances of device_name, so we show the first
        # instance's attributes.
        G = self.service.get_networkx_graph()
        first_instance = next((i for i in self.service.infrastructure.instances if i.device == device_name), None)
        instance_prefix = f"{first_instance.name}.0." if first_instance is not None else None

        nodes = []
        for node_id, node_type in device_data.nodes.items():
            parts = node_id.split(".")
            # Skip composed device sub-components at this level (e.g., cx5_100gbe.0.pcie_endpoint.0)
            if len(parts) > 2:
                continue

            comp_name = parts[0]
            drillable = node_type == "device" and comp_name in self.all_device_names
            style = self._get_style(node_type)
            desc = comp_descriptions.get(comp_name, "")

            title = f"Component: {node_id}\nType: {node_type}\nDescription: {desc}"
            if instance_prefix is not None:
                extra = self._extra_attrs_text(G.nodes.get(instance_prefix + node_id, {}))
                if extra:
                    title += "\n" + extra

            nodes.append({
                "id": node_id,
                "label": f"{comp_name}[{parts[1]}]",
                "title": title,
                "type": node_type,
                "shape": style.get("shape", "dot"),
                "image": style.get("image"),
                "size": style.get("size", 16),
                "drillable": drillable,
                "drillTarget": f"{comp_name}.json" if drillable else None,
            })

        # Build edges : map composed device sub-components to parent nodes
        node_ids = {n["id"] for n in nodes}
        raw_edges = []
        seen = set()

        for src, edge_list in device_data.edges.items():
            src_mapped = src if src in node_ids else self._map_to_parent(src)
            if not src_mapped or src_mapped not in node_ids:
                continue
            for dst, link in edge_list:
                dst_mapped = dst if dst in node_ids else self._map_to_parent(dst)
                if not dst_mapped or dst_mapped not in node_ids:
                    continue
                edge_key = (min(src_mapped, dst_mapped), max(src_mapped, dst_mapped), link)
                if edge_key in seen:
                    continue
                seen.add(edge_key)

                title = f"Link: {link}"
                if instance_prefix is not None:
                    edge_data = G.get_edge_data(instance_prefix + src, instance_prefix + dst, default={})
                    extra = self._extra_attrs_text(edge_data, exclude={"link"})
                    if extra:
                        title += "\n" + extra

                raw_edges.append({
                    "from": src_mapped, "to": dst_mapped, "link": link,
                    "color": self._get_link_color(link), "title": title, "label":link,
                })

        return {
            "nodes": nodes,
            "edges": self._collapse_parallel_edges(raw_edges),
        }

    def _generate_instance_json(self):
        """Generate the top-level infrastructure view JSON.
        returns:
            dict: vis.js-ready JSON with "nodes" and "edges" keys."""
        G = self.service.get_networkx_graph()

        # Instance nodes
        nodes = []
        group_of = {}
        plane_of = self._instance_planes()   # TEMP(planes)
        for instance in self.service.infrastructure.instances:
            device_name = instance.device
            for idx in range(instance.count):
                is_host = device_name in self.host_names
                is_switch = device_name in self.switch_names
                node_type = "host" if is_host else ("switch" if is_switch else "other")
                drillable = device_name in self.service._device_data

                if is_switch:
                    style = self.NODE_STYLES["switch_dev"]
                elif is_host:
                    style = self.NODE_STYLES.get(device_name, self.NODE_STYLES.get(instance.name, self.NODE_STYLES["host"]))
                else:
                    style = self.NODE_STYLES["custom"]

                nodes.append({
                    "id": f"{instance.name}_{idx}",
                    "label": f"{instance.name}[{idx}]",
                    "title": f"Device: {device_name}\nInstance: {instance.name}[{idx}]\nType: {node_type}",
                    "type": node_type, "device": device_name,
                    "shape": style.get("shape", "dot"), "image": style.get("image"),
                    "color": style.get("color"), "size": style.get("size", 16),
                    "drillable": drillable,
                    "drillTarget": f"{device_name}.json" if drillable else None,
                })
                # TEMP(planes)
                plane = plane_of.get(f"{instance.name}_{idx}")
                if plane is not None:
                    nodes[-1]["plane"] = plane
                    nodes[-1]["title"] += f"\nPlane: {plane}"
                group_of[f"{instance.name}_{idx}"] = instance.name

        # Infrastructure edges from NetworkX graph
        raw_edges = []
        for u, v, data in G.edges(data=True):
            u_parts = u.split(".")
            v_parts = v.split(".")
            u_inst = f"{u_parts[0]}_{u_parts[1]}"
            v_inst = f"{v_parts[0]}_{v_parts[1]}"
            if u_inst == v_inst:
                continue

            link = data.get("link", "unknown")
            bw = ""
            for infra_link in self.service.infrastructure.links:
                if infra_link.name == link:
                    if hasattr(infra_link, 'physical') and infra_link.physical is not None:
                        bw_obj = infra_link.physical.bandwidth
                        if hasattr(bw_obj, 'gigabits_per_second') and bw_obj.gigabits_per_second:
                            bw = f" ({bw_obj.gigabits_per_second}G)"
                    break

            title = f"Link: {link}{bw}"
            extra = self._extra_attrs_text(data, exclude={"link"})
            if extra:
                title += "\n" + extra

            raw_edges.append({
                "from": u_inst, "to": v_inst, "link": link,
                "color": self._get_link_color(link), "title": title,"label":link,
            })
            # TEMP(planes): a link belongs to the plane of its switch end(s) and
            # takes that plane's colour.
            edge_planes = {plane_of[i] for i in (u_inst, v_inst) if i in plane_of}
            if len(edge_planes) == 1:
                plane = edge_planes.pop()
                raw_edges[-1].update({
                    "plane": plane, "color": self._plane_color(plane),
                    "title": f"{title}\nPlane: {plane}",
                })

        edges = self._collapse_parallel_edges(raw_edges)

        # Precomputed positions: the browser draws these directly instead of
        # running vis.js's hierarchical layout and physics, which is what makes
        # large fabrics slow to open.
        layout = self._compute_layout(nodes, edges, group_of)
        for n in nodes:
            n.update(layout[n["id"]])
        self._instance_group_of = group_of

        view = {
            "nodes": nodes,
            "edges": edges,
        }
        # TEMP(planes)
        planes = sorted(set(plane_of.values()))
        if planes:
            view["planes"] = planes
            view["planeColors"] = {str(p): self._plane_color(p) for p in planes}
        return view

    @staticmethod
    def _load_infrastructure(input_file):
        """load the yaml/json file
        Params:
                input_file: given yaml/json file, or '-' to read from stdin
                infrastructure: infrastructure object"""
        if not input_file:
            raise ValueError("Either input_file or infrastructure must be provided")
        try:
            if input_file == "-":
                raw = sys.stdin.read()
                try:
                    data = json.loads(raw)
                except (JSONDecodeError, ValueError):
                    data = yaml.safe_load(raw)
            else:
                with open(input_file, "r", encoding="utf-8") as f:
                    try:
                        data = json.load(f)
                    except (JSONDecodeError, ValueError):
                        f.seek(0)
                        data = yaml.safe_load(f)
        except FileNotFoundError:
            raise FileNotFoundError(f"Input file not found: '{input_file}'")
        except YAMLError as e:
            raise ValueError(f"Invalid YAML in '{input_file}': {e}")


        infrastructure = Infrastructure()
        annotations = None
        if "infrastructure" and "annotations" in data:
            infrastructure.deserialize(data["infrastructure"])
            if "annotations" in data and len(data["annotations"]) > 0:
                annotations = Annotation()
                annotations.deserialize(data["annotations"])
        else:
            infrastructure.deserialize(data)
        return infrastructure, annotations

    #copying the frontend files to user's output directory
    def _copy_frontend(self):
        """Copy frontend files to the output directory."""
        frontend_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontend")
        for item in ["index.html", "css", "js", "svg_images"]:
            src = os.path.join(frontend_src, item)
            if not os.path.exists(src):
                continue
            dst = os.path.join(self.output_dir, item)
            if os.path.isdir(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)


def run_visualizer(input_file=None, infrastructure=None, annotations=None, output="./viz", hosts=(), switches=()):
    """
    entry point to visualizer
    Params:
        input_file: Path to YAML/JSON file. May hold a plain infrastructure
            definition, or the combined infrastructure+annotations structure
            returned by get_graph(INFRAGRAPH). Ignored if infrastructure is given.
        infrastructure: Infrastructure object
        annotations: Optional Annotation object/dict/str applied to the graph.
            Takes precedence over any annotations loaded from input_file.
        output: Output directory path
        hosts: Host names
        switches: Switch names
    """
    if infrastructure is None:
        # Load infrastructure (file may hold a plain infrastructure definition,
        # or the combined infrastructure+annotations structure from get_graph)
        infrastructure, loaded_annotations = Visualizer._load_infrastructure(input_file)
        if annotations is None:
            annotations = loaded_annotations

    service = InfraGraphService()
    service.set_graph(infrastructure)
        # set the annotations here
    if annotations is not None:
        service.annotate_graph(annotations)
    Visualizer(service, output=output, hosts=hosts, switches=switches)

