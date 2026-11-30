"""

Python slice notation is a concise and powerful syntax for extracting a subset of elements from a sequence such as a list, tuple, or string. It uses square brackets with up to three optional parameters separated by colons inside: start:stop:step.
- start is the index where the slice begins (inclusive). Defaults to 0 if omitted.
- stop is the index where the slice ends (exclusive). Defaults to the length of the sequence if omitted.
- step is the interval between elements in the slice. Defaults to 1 and can be negative for reversing the sequence.

"""

import re
import json
import yaml
import warnings
import networkx
from networkx import Graph
from networkx.readwrite import json_graph
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Union
from itertools import product as iterproduct
from infragraph import *
from infragraph.schema_errors import SchemaAnnotationError


class GraphError(Exception):
    """Custom exception for graph-related errors."""
    pass

class InfrastructureError(Exception):
    """Custom exception for infrastructure related errors"""
    pass

def _schema_support() -> Any:
    """Load schema_annotations on first use, its dependencies are optional."""
    try:
        from infragraph import schema_annotations
    except ImportError as e:
        raise InfrastructureError(
            f"Schema support is not installed ({e}), install infragraph[schemas]"
        ) from e
    return schema_annotations


@contextmanager
def _schema_errors() -> Iterator[None]:
    """Report schema annotation failures as infrastructure errors."""
    try:
        yield
    except SchemaAnnotationError as e:
        raise InfrastructureError(str(e)) from e


# undo actions of an annotate_graph call, each a function and its arguments,
# run in reverse order on failure
_UndoJournal = List[Tuple[Callable[..., None], Tuple[Any, ...]]]


class InstanceData:
    def __init__(self, device_name: str, count: int):
        self.device_name = device_name
        self.count = count

class DeviceData:
    def __init__(self):
        self.nodes = {}
        self.components = {}
        self.edges = {}
        self.links = {}
    
    def add_edge(self, ep1, ep2, link):
        if ep1 in self.edges:
            self.edges[ep1].append((ep2, link))
        else:
            self.edges[ep1] = [(ep2, link)]

class InfraGraphService(Api):
    """InfraGraph Services"""

    _IMMUTABLE_ATTRIBUTES: frozenset[str] = frozenset(
        {"type", "instance", "instance_idx", "device", "composed_device", "link"}
    )

    # Node and graph attributes that carry schema data, set by the service.
    _SCHEMA_ATTRIBUTES: frozenset[str] = frozenset({"schemas", "documents", "references"})

    # Short forms for physical link unit choices used in edge attribute strings.
    _UNIT_ABBREVIATIONS: Dict[str, str] = {
        "gigabits_per_second": "Gbps",
        "gigabytes_per_second": "GBps",
        "gigatransfers_per_second": "GT/s",
        "ms": "ms",
        "us": "us",
        "ns": "ns",
    }

    def __init__(self):
        super().__init__()
        self._graph: Graph = Graph()
        self._device_data = {}
        self._instance_data = {}
        self._graph_node_prefix_map: Dict[str, List[str]] = {}
        self._link_to_edges_map: Dict[str, List[Tuple[str, str]]] = {}
        self._infrastructure: Infrastructure = Infrastructure()
        # schema namespace -> validator
        self._schema_validators: Dict[str, Any] = {}
        # document name -> (namespace, decoded value, canonical json)
        self._documents: Dict[str, Tuple[str, Any, str]] = {}
        # graph node -> ordered (document, pointer) references
        self._node_references: Dict[str, List[Tuple[str, str]]] = {}

    @property
    def infrastructure(self) -> Infrastructure:
        """Return the current backing store infrastructure"""
        return self._infrastructure

    def get_openapi_schema(self) -> str:
        """Returns the InfraGraph openapi.yaml schema definition"""
        with open("docs/openapi.yaml", "rt", encoding="utf-8") as fp:
            return fp.read()

    def get_networkx_graph(self) -> Graph:
        """Returns the current infrastructure as a networkx graph object."""
        if self._graph is None:
            raise ValueError("The networkx graph has not been created. Please call set_graph() first.")
        return self._graph

    def _resolve_slice_indices(self, slice_expr: str, count: Optional[int], context: str) -> List[int]:
        """Resolve the contents of a single [..] slice expression to a list of indices.

        Supports full python slice syntax — "", ":", "1:", ":-1", "::2", "1:5:2", "3" —
        using `count` (the number of instances/components available) to resolve any
        omitted or negative bound. If `count` is unknown, only a fully-specified,
        non-negative "start:stop[:step]" or a single non-negative index can be resolved.
        """
        parts = slice_expr.split(":")
        if len(parts) > 3:
            raise InfrastructureError(f"Invalid slice '[{slice_expr}]' in '{context}'")

        to_int = lambda p: int(p) if p != "" else None

        if len(parts) == 1:
            if parts[0] == "":
                start, stop, step = None, None, None
            else:
                idx = to_int(parts[0])
                if idx < 0:
                    if count is None:
                        raise InfrastructureError(
                            f"Cannot resolve negative index '[{slice_expr}]' for '{context}': "
                            "count is unknown, call set_graph() first"
                        )
                    idx += count
                return [idx]
        else:
            start = to_int(parts[0])
            stop = to_int(parts[1])
            step = to_int(parts[2]) if len(parts) == 3 else None

        if count is not None:
            return list(range(*slice(start, stop, step).indices(count)))

        # count unknown — only fully explicit, non-negative bounds can be resolved
        if start is None or stop is None or start < 0 or stop < 0:
            raise InfrastructureError(
                f"Cannot resolve slice '[{slice_expr}]' for '{context}': "
                "count is unknown, call set_graph() first"
            )
        return list(range(start, stop, step if step is not None else 1))

    def expand_node_string(self, s: str) -> List[str]:
        """
        Needs to be called after set_graph API
        Expand a device/component string with slice notation into dot-notation paths.

        Format: name[slice]name[slice]... where [slice] follows python slice syntax
        (start:stop:step, all parts optional, negative indices allowed) or a single
        index. Counts for open-ended/negative slices are resolved from `_instance_data`
        (for the leading instance name) and `_device_data` (for nested component names).
        Segments without a slice are kept as-is. Results are the cartesian product of
        all segment expansions, joined with '.'.

        Examples:
            "dgx"              -> ["dgx"]
            "dgx[0:3]"         -> ["dgx.0", "dgx.1", "dgx.2"]
            "dgx[:]"           -> ["dgx.0", ..., "dgx.(count-1)"]
            "dgx[:-1]"         -> ["dgx.0", ..., "dgx.(count-2)"]
            "dgx[1:]"          -> ["dgx.1", ..., "dgx.(count-1)"]
            "dgx[0:2]cpu[0:2]" -> ["dgx.0.cpu.0", "dgx.0.cpu.1",
                                    "dgx.1.cpu.0", "dgx.1.cpu.1"]
        """
        if not s:
            return []

        if "." in s:
            return [s]

        # Parse the input string into (name, slice_expr) pairs. The regex matches a
        # name (alphanumeric/underscore/hyphen) optionally followed by a [..] slice.
        # slice_expr is None when no brackets are present, and "" for empty brackets "[]".
        pattern = r'([A-Za-z0-9_-]+)(?:\[([^\]]*)\])?'
        matches = list(re.finditer(pattern, s))

        if not matches:
            return [s]

        segments: List[List[str]] = []
        device_name: Optional[str] = None

        for i, match in enumerate(matches):
            name = match.group(1)
            slice_expr = match.group(2)

            if i == 0 and name in self._instance_data:
                count = self._instance_data[name].count
                device_name = self._instance_data[name].device_name
            elif device_name is not None and name in self._device_data.get(device_name, DeviceData()).components:
                count = self._device_data[device_name].components[name]
            else:
                count = None

            if slice_expr is None:
                # No slice — segment is a single plain name
                segments.append([name])
            else:
                indices = self._resolve_slice_indices(slice_expr, count, context=s)
                segments.append([name + "." + str(idx) for idx in indices])

            # If this segment names a device, chain into it for the next segment's count lookup.
            if name in self._device_data:
                device_name = name

        # Compute the cartesian product across all segments and join with '.'
        # e.g. ["dgx.0", "dgx.1"] x ["cpu.0", "cpu.1"]
        #   -> ["dgx.0.cpu.0", "dgx.0.cpu.1", "dgx.1.cpu.0", "dgx.1.cpu.1"]
        result: List[str] = []

        for combo in iterproduct(*segments):
            result.append(".".join(combo))

        return result

    def _expand_device_endpoint(
        self,
        device_name: str,
        endpoint: DeviceEndpoint,
    ) -> List[List[str]]:
        """
        Expand a device endpoint into its fully qualified dot-notation representation.

        Args:
            device_name (str): Name of the root device.
            endpoint (DeviceEndpoint): Endpoint expression to expand.

        General Process:
        - Split the endpoint string by "." to obtain individual endpoint elements.
        - Retrieve the corresponding DeviceData object from `device_dict`
        using `device_name`.
        - For each endpoint element:
            - Validate that the component exists in the current DeviceData.
            - Validate index ranges (including single index and slice syntax).
            - Expand the component into dot notation (e.g., "<component>.<index>").
            - Store the expanded results.
            - If the component represents a DEVICE-type component, update
            `device_name` and retrieve the nested DeviceData for the next iteration.
        - Continue iterating until all endpoint elements are processed.
        - Return the fully expanded list of dot-notation endpoint paths.

        Example 1:
            device_name = "server"
            endpoint = "nic[0]"

            - Split into: ["nic[0]"]
            - Validate "nic" against server DeviceData.
            - Expand to: ["nic.0"]
            - Return: ["nic.0"]

        Example 2:
            device_name = "server"
            endpoint = "cx5[0:2].pcie_endpoint[0]"

            - Split into: ["cx5[0:2]", "pcie_endpoint[0]"]
            - Expand "cx5[0:2]" → ["cx5.0", "cx5.1"]
            (component is of type DEVICE, so device_name becomes "cx5")
            - Retrieve DeviceData for "cx5"
            - Expand "pcie_endpoint[0]" → ["pcie_endpoint.0"]
            - Compute cartesian product with previous expansions:
                ["cx5.0.pcie_endpoint.0",
                "cx5.1.pcie_endpoint.0"]

        Returns:
            List[str]: Fully expanded endpoint paths in dot notation.
        """
        endpoints = []
        qualified_endpoints = []
        if isinstance(endpoint, DeviceEndpoint):
            device_endpoint = endpoint.device
            component_endpoint = endpoint.component
        else:
            raise InfrastructureError(f"Endpoint {type(endpoint)} is not valid")
        
        ce = component_endpoint
        if device_endpoint is not None:
            ce = device_endpoint + "." + ce
        for endpoint_element in ce.split("."):
            # if element is component
            component_name = endpoint_element.split("[")[0]
            if component_name in self._device_data[device_name].components:
                component_count = self._device_data[device_name].components[component_name]
                _, c_indices = self._split_endpoint(component_count, endpoint_element)
                generated_endpoints = []
                for idx in c_indices:
                    generated_endpoints.append(f"{component_name}.{idx}")

                if len(qualified_endpoints) == 0:
                    qualified_endpoints.extend(generated_endpoints)
                
                else:
                    temp_endpoints = qualified_endpoints.copy()
                    qualified_endpoints = []
                    for parent_endpoint in temp_endpoints:
                        for child_endpoint in generated_endpoints:
                            qualified_endpoints.append(parent_endpoint + "." + child_endpoint)
            device_name = component_name
        endpoints.append(qualified_endpoints)
        return endpoints
    
    def _expand_instance_endpoint(
        self,
        instance: Instance,
        endpoint: InfrastructureEndpoint,
    ) -> List[List[str]]:
        """Return a list for every instance index to a list of fully qualified instance endpoint names"""
        endpoints = []
        qualified_endpoints = []
        if isinstance(endpoint, InfrastructureEndpoint):
            device_endpoint = endpoint.instance
            component_endpoint = endpoint.component
            device_name = instance.device
        else:
            raise InfrastructureError(f"Endpoint {type(endpoint)} is not valid")
        
        # device endpoint here:
        _, d_indices = self._split_endpoint(instance.count, device_endpoint)

        for endpoint_element in component_endpoint.split("."):
            # if element is component
            component_name = endpoint_element.split("[")[0]
            if component_name in self._device_data[device_name].components:
                component_count = self._device_data[device_name].components[component_name]
                _, c_indices = self._split_endpoint(component_count, endpoint_element)
                generated_endpoints = []
                for idx in c_indices:
                    generated_endpoints.append(f"{component_name}.{idx}")
                if len(qualified_endpoints) == 0:
                    qualified_endpoints.extend(generated_endpoints)
                else:
                    temp_endpoints = qualified_endpoints.copy()
                    qualified_endpoints = []
                    for parent_endpoint in temp_endpoints:
                        for child_endpoint in generated_endpoints:
                            qualified_endpoints.append(parent_endpoint + "." + child_endpoint)
            device_name = component_name
        # before we add we can expand device endpoint here:
        device_endpoints = []
        for device_idx in d_indices:
            device_endpoints.append(f"{instance.name}.{device_idx}")
        
        temp_endpoints = qualified_endpoints.copy()
        qualified_endpoints = []
        for device_endpoint in device_endpoints:
            for child_endpoint in temp_endpoints:
                qualified_endpoints.append(device_endpoint + "." + child_endpoint)
        # merge them
        endpoints.append(qualified_endpoints)
        return endpoints

    def _parse_device_components(self):
        """
        Parse infrastructure devices and their components, and construct a DeviceData
        object for each device.

        For every parsed device:
        - A DeviceData instance is created.
        - All device components are stored in the `nodes` dictionary of the DeviceData
        object, where:
            - Key: "<component_name>.<index>"
            - Value: Component type (e.g., "switch", "cpu", "xpu", "nic", "custom", etc.)

        Each DeviceData object is then stored in `self._device_data`, where:
        - Key: device.name
        - Value: Corresponding DeviceData instance
        """

        for device in self._infrastructure.devices:
            # iterate the components and generate component-node information
            dd = DeviceData()
            for component in device.components:
                for index in range(component.count):
                    
                    if component.choice == Component.CUSTOM:
                        component_type = component.custom.type
                    else:
                        component_type = component.choice
                    dd.nodes[component.name + "." + str(index)] = component_type
                dd.components[component.name] = component.count
            for link in device.links:
                dd.links[link.name] = link
            self._device_data[device.name] = dd
            
    def _parse_device_edges(self):
        """
        Parse infrastructure devices and their edges.

        For each device:
        - Parse all defined edges between components.
        - Expand each edge into dot notation (e.g., "<component>.<index>").
        - Store the expanded edge information in the corresponding DeviceData object.

        The resulting edges are associated with their respective device’s DeviceData
        instance for further processing.
        """
        for device in self._infrastructure.devices:
            # iterate the devices and generate - expand edges
            # expand edges here:
            dd = self._device_data[device.name]
            for edge in device.edges:
                endpoints1 = self._expand_device_endpoint(device.name, edge.ep1)
                endpoints2 = self._expand_device_endpoint(device.name, edge.ep2)
                for src_eps, dst_eps in [(x, y) for x, y in zip(endpoints1, endpoints2)]:
                    if edge.scheme == DeviceEdge.MANY2MANY:  # cartesion product
                        for src, dst in [(x, y) for x in src_eps for y in dst_eps]:
                            if src == dst:
                                continue
                            dd.add_edge(src, dst, edge.link)
                            
                    elif edge.scheme == DeviceEdge.ONE2ONE:  # meshed product
                        for src, dst in [(x, y) for x, y in zip(src_eps, dst_eps)]:
                            if src == dst:
                                continue
                            dd.add_edge(src, dst, edge.link)
                    else:
                        raise NotImplementedError(f"Edge creation scheme {edge.scheme} is not supported")

    def _parse_edge_instance(self, endpoint: InfrastructureEndpoint) -> Tuple[Instance, Device]:
        """Given an infrastructure endpoint return the Instance and Device"""
        device_instance = endpoint.instance.split(".")[0] 
        instance_name = device_instance.split("[")[0]
        for instance in self._infrastructure.instances:
            if instance.name == instance_name:
                return instance
        raise InfrastructureError(f"Instance '{instance_name}' does not exist in infrastructure instances")

    def _parse_infrastructure_edges(self):
        """
        This parses the global infrastructure edges and expands the instances and endpoints
        """
        infrastructure_links = {link.name: link for link in self._infrastructure.links}
        for edge in self._infrastructure.edges:
            instance1 = self._parse_edge_instance(edge.ep1)
            endpoints1 = self._expand_instance_endpoint(instance1, edge.ep1)
            instance2 = self._parse_edge_instance(edge.ep2)
            endpoints2 = self._expand_instance_endpoint(instance2, edge.ep2)
            edge_attrs = self._link_edge_attrs(edge.link, infrastructure_links.get(edge.link))
            for src_eps, dst_eps in [(x, y) for x, y in zip(endpoints1, endpoints2)]:
                if edge.scheme == InfrastructureEdge.MANY2MANY:  # cartesion product
                    for src, dst in [(x, y) for x in src_eps for y in dst_eps]:
                        if src == dst:
                            continue 
                        self._graph.add_edge(src, dst, **edge_attrs)
                elif edge.scheme == InfrastructureEdge.ONE2ONE:  # meshed product
                    for src, dst in [(x, y) for x, y in zip(src_eps, dst_eps, strict=False)]:
                        if src == dst:
                            continue
                        self._graph.add_edge(src, dst, **edge_attrs)
                else:
                    raise NotImplementedError(f"Edge creation scheme {edge.scheme} is not supported")

    def _link_edge_attrs(self, link_name: str, link_obj) -> Dict[str, Any]:
        """Build the edge attribute dict for a link.

        Always includes the link name. For each physical property that is
        set (bandwidth, latency), the value and its unit are attached as a
        "<value> <unit>" string using the short-form unit, e.g.:
            {"link": "ici", "bandwidth": "1400 Gbps", "latency": "5 ns"}
        """
        attrs: Dict[str, Any] = {"link": link_name}
        if link_obj is not None and link_obj.physical is not None:
            for property_name in ("bandwidth", "latency"):
                physical_property = getattr(link_obj.physical, property_name)
                if physical_property is None or physical_property.choice is None:
                    continue
                value = getattr(physical_property, physical_property.choice)
                if value is None:
                    continue
                unit = self._UNIT_ABBREVIATIONS.get(physical_property.choice, physical_property.choice)
                attrs[property_name] = f"{value} {unit}"
        return attrs

    def _generate_device_data(self):
        """
        Generate device data, including all components and edges defined within a
        device definition.

        This method:
        - Parses and constructs all components belonging to the device.
        - Parses and registers all edges between components.
        - Creates a dict in self: _device_data with key as device name and value as the DeviceData obj
        that holds the nodes and edges present inside a device
        """

        self._parse_device_components()
        self._parse_device_edges()
    
    def _generate_device_nodes(self, instance_name: str, device_name: str):
        """
        Generate NetworkX nodes for a given device instance.

        Args:
            device_name (str): Name of the device definition.
            instance_name (str): Fully qualified instance name used as prefix
                for graph node creation.

        Process:
        - Retrieve the corresponding DeviceData object using `device_name`.
        - Iterate over the `nodes` dictionary of the DeviceData object:
            - Key: "<component_name>.<component_index>"
            - Value: Component type (e.g., DEVICE, CPU, NIC, SWITCH, etc.)

        For each component:
        - If the component type is DEVICE:
            - Perform a recursive call to expand the nested device.
            - The new instance name is constructed as:
                instance_name + "." + component_name
            - The new device name is derived from:
                component_name (without the index)
        - If the component is any non-DEVICE type:
            - Add the node to the NetworkX graph.
            - Prefix the node name with `instance_name` to ensure uniqueness.

        This method recursively expands all nested DEVICE components
        and adds leaf-level components as graph nodes.
        """
        device_data = self._device_data[device_name]
        # get the nodes
        for component_name, component_type in device_data.nodes.items():
            if component_type == Component.DEVICE:
                # recursive call here
                self._generate_device_nodes(instance_name=instance_name + "." + component_name, device_name=component_name.split(".")[0])
            # we add others
            else:
                instance, index = instance_name.rsplit(".", 1)
                self._graph.add_node(
                    instance_name + "." + component_name,
                    type=component_type,
                    instance=instance,
                    instance_idx=int(index),
                    device=device_name,
                    composed_device=instance_name,
                )
    
    def _generate_composed_edges(self, instance_name, device_name):
        """
        Recursively generate composed (nested) device edges using a depth-first strategy.

        Process:
        - Retrieve the corresponding DeviceData object from `_device_data`
        using the provided `device_name`.
        - Iterate over the `nodes` dictionary (components) of the device.
        - For each component:
            - If the component type is DEVICE:
                - Construct the new instance prefix by appending the component
                name to the current `instance_name`.
                - Perform a recursive call using:
                    - The nested device name
                    - The updated instance prefix
                - Continue this process until a component is reached that
                does not contain further DEVICE definitions.

        Traversal Strategy:
        - This method follows a Depth-First Search (DFS) approach.
        - Recursion continues down the hierarchy until leaf components
        (non-DEVICE types) are reached.

        Edge Generation:
        - Once the recursion reaches the deepest level (no further DEVICE
        components), iterate over the `edges` dictionary of that device.
        - Add each edge to the NetworkX graph.
        - During each recursive level, the `instance_name` prefix is extended,
        ensuring that all generated edges are fully qualified
        (e.g., parent.child.subchild.component).

        This guarantees that all nested device edges are expanded and added
        to the graph with correct hierarchical instance naming.
        """
        device_data = self._device_data[device_name]
        for component_name, component_type in device_data.nodes.items():
            if component_type == Component.DEVICE:
                self._generate_composed_edges(instance_name=instance_name + "." + component_name, device_name=component_name.split(".")[0])

            for endpoint_1, endpoint_list in device_data.edges.items():
                for dest_endpoint_tuple in endpoint_list:
                    source = instance_name + "." + endpoint_1
                    destination = instance_name + "." + dest_endpoint_tuple[0]
                    link = dest_endpoint_tuple[1]
                    self._graph.add_edge(source, destination, **self._link_edge_attrs(link, device_data.links.get(link)))

    def _generate_device_edges(self, instance_name: str, device_name: str):
        """
        Generate and add edges to the NetworkX graph for a given device instance.

        Args:
            device_name (str): Name of the device definition.
            instance_name (str): Fully qualified instance name used as prefix
                for graph edge creation.

        Process:
        - Retrieve the corresponding DeviceData object using `device_name`.
        - Iterate over the `edges` dictionary of the DeviceData object:
            - Key: ep1 (e.g., "nic.0")
            - Value: Tuple of (ep2, link_name)
            (e.g., ("cpu.0", "pcie"))

        For each edge:
        - Prefix both endpoints with `instance_name` to construct the fully
        qualified graph edge.
        - Add the edge to the NetworkX graph, preserving the link metadata
        (e.g., link name).

        Composed Devices:
        - If a component is of type DEVICE, recursively call
        `_generate_composed_edges` to:
            - Retrieve the nested device’s DeviceData.
            - Generate and add all internal edges of that composed device.
        - This ensures that both top-level and nested device edges are
        fully expanded into the graph.

        Examples:

        1) Simple Component Edge
        Device: server
        Edge definition:
            nic[0] - cpu[0] (link: pcie)

        Stored in edges dict as (from device - edge expansion):
            "nic.0" -> ("cpu.0", "pcie")

        For instance "server.0", the resulting graph edge:
            "server.0.nic.0" -- "server.0.cpu.0"
            (link="pcie")

        2) Composed Device Edge
        Device: server
        Edge definition:
            cx5[0].pcie_endpoint[0] - pcie_slot[0] (link: pcie)

        Stored in edges dict as (from device - edge expansion):
            "cx5.0.pcie_endpoint.0" -> ("pcie_slot.0", "pcie")

        For instance "server.0", partial expanded edge:
            "server.0.cx5.0.pcie_endpoint.0"
                --
            "server.0.pcie_slot.0"
            (link="pcie")

        A recursive call then retrieves all internal edges of device "cx5"
        and adds them to the graph with the appropriate instance prefix.

        This method ensures that all direct and recursively composed device
        edges are fully represented in the NetworkX graph.
        """
        device_data = self._device_data[device_name]
        for src_endpoint, endpoint_list in device_data.edges.items():
            for dest_endpoint in endpoint_list:
                source = instance_name + "." + src_endpoint
                destination = instance_name + "." + dest_endpoint[0]
                link = dest_endpoint[1]
                self._graph.add_edge(source, destination, **self._link_edge_attrs(link, device_data.links.get(link)))
        self._generate_composed_edges(instance_name, device_name)
         
    def _generate_instance_data(self):
        """
        Iterate over all infrastructure instances and generate their expanded
        topology (nodes and edges).

        This method:
        - Iterates through each infrastructure definition.
        - For each infrastructure item, iterates over the declared instance count.
        - For every instance, recursively generates all nodes and edges of the device.
        - Uses the corresponding DeviceData object from the `_device_data` dictionary
        as the source of component and edge definitions.

        The result is a fully expanded representation of all infrastructure
        instances, including their recursively resolved components and
        interconnections.
        """
        for instance in self._infrastructure.instances:
            # get the device name
            device_name = instance.device
            count = instance.count
            instance_name = instance.name
            self._instance_data[instance_name] = InstanceData(device_name, count)
            for index in range(0, count):
                # call the specific class
                
                instance_name = instance.name + "." + str(index)
                # generate node and edges
                self._generate_device_nodes(instance_name, device_name)
                self._generate_device_edges(instance_name, device_name)
            
    def set_graph(self, payload: Union[str, Infrastructure]) -> None:
        """Generates a networkx graph, validates it and if there are no problems
        returns the networkx graph as a serialized json string.

        - adds component attributes as node attributes
            - for example a component with a name of "a100" and type of "xpu" will be added
            to a fully qualified endpoint node of "dgxa100.0.xpu.0" with attribute "xpu"="a100"
            allowing for a lookup using networkx.get_node_attributes(graph, 'xpu')
        - adds annotations as node attributes if applicable
            - if an annotation has an endpoint, the data is added to the node as attributes
        """
        previous = self._snapshot_graph_state()
        try:
            self._set_graph(payload)
        except BaseException:
            self._restore_graph_state(previous)
            raise

    def _snapshot_graph_state(self) -> Dict[str, Any]:
        """Capture the mutable graph state so a failed call can be reverted."""
        return {
            # _set_graph builds a new graph, the old one is never modified
            "_graph": self._graph,
            "_device_data": dict(self._device_data),
            "_instance_data": dict(self._instance_data),
            "_graph_node_prefix_map": dict(self._graph_node_prefix_map),
            "_link_to_edges_map": dict(self._link_to_edges_map),
            "_infrastructure": self._infrastructure,
            "_schema_validators": dict(self._schema_validators),
            "_documents": dict(self._documents),
            "_node_references": self._node_references,
        }

    def _restore_graph_state(self, snapshot: Dict[str, Any]) -> None:
        for name, value in snapshot.items():
            setattr(self, name, value)

    def _set_graph(self, payload: Union[str, Infrastructure]) -> None:
        if isinstance(payload, str):
            self._infrastructure = Infrastructure().deserialize(payload)
        else:
            self._infrastructure = payload
        # compile the schemas first
        validators = self._compile_schemas(self._infrastructure)
        self._schema_validators = validators
        self._documents = {}
        self._node_references = {}
        # Initialize an empty graph, populate it with device and instance nodes, validate the resulting device edges and infrastructure edges, run final graph-wide validation, and then build the prefix and link lookup maps used for fast endpoint resolution.
        self._graph = Graph()
        if self._infrastructure.name:
            self._graph.graph["name"] = self._infrastructure.name
        if self._infrastructure.description:
            self._graph.graph["description"] = self._infrastructure.description
        self._generate_device_data()
        self._generate_instance_data()
        self._validate_device_edges()
        self._parse_infrastructure_edges()
        self._validate_graph()
        self._build_prefix_map()
        self._build_link_map()
        self._publish_schema_data([])

    @staticmethod
    def _compile_schemas(infrastructure: Infrastructure) -> Dict[str, Any]:
        validators = {}
        if not infrastructure.schemas:
            return validators
        schema_annotations = _schema_support()
        for schema in infrastructure.schemas:
            if schema.namespace in validators:
                raise InfrastructureError(f"Duplicate schema namespace: {schema.namespace}")
            with _schema_errors():
                validators[schema.namespace] = schema_annotations.compile_validator(schema)
        return validators

    def _validate_device_edges(self):
        """Ensure that there are no edges between device instances
        - TBD: in the case of device within device?"""
        for ep1, ep2 in self._graph.edges():
            if ep1.split(".")[0:2] != ep2.split(".")[0:2]:
                raise InfrastructureError(f"Edge not allowed between endpoint {ep1} and endpoint {ep2}")

    def _validate_graph(self):
        """Validate the network graph

        - the "degree" of a node refers to the number of edges connected to that node
            - the infrastructure requires all component nodes within a device be connected
            - not all devices need to be connected to another device which allows for under utilization to be identified
        """
        networkx.is_connected(self._graph)
        zero_degree_nodes = [n for n, d in self._graph.degree() if d == 0]
        if len(zero_degree_nodes) > 0:
            warnings.warn(f"Infrastructure has nodes that are not connected: {zero_degree_nodes}")
        self_loops = list(networkx.nodes_with_selfloops(self._graph))
        if len(self_loops) > 0:
            raise GraphError(f"Infrastructure has nodes with self loops: {self_loops}")
        
    def _build_partial_graph(self) -> Graph:
        partial_graph = Graph(**self._graph.graph)
        for node, data in self._graph.nodes(data=True):
            filtered = {k: v for k, v in data.items() if k not in self._IMMUTABLE_ATTRIBUTES}
            partial_graph.add_node(node, **filtered)
        for ep1, ep2, data in self._graph.edges(data=True):
            filtered = {k: v for k, v in data.items() if k not in self._IMMUTABLE_ATTRIBUTES}
            partial_graph.add_edge(ep1, ep2, **filtered)
        return partial_graph

    def get_graph(self, request: GraphRequest) -> str:
        """Returns the current networkx graph as a serialized json string."""
        if self._graph is None:
            raise ValueError("The networkx graph has not been created. Please call set_graph() first.")

        if request.choice == request.INFRAGRAPH:
            return self.populate_infragraph_dict(self._graph, request.infragraph.annotations.choice)

        is_full = request.networkx.annotations.choice == "full"
        graph = self._graph if is_full else self._build_partial_graph()
        return yaml.dump(json_graph.node_link_data(graph, edges="edges"))

    def _publish_schema_data(
        self,
        nodes: Iterable[str],
        journal: Optional[_UndoJournal] = None,
        schemas: bool = True,
        documents: bool = True,
    ) -> None:
        """Expose schema data in the networkx graph.

        - graph attribute schemas: declared schema definitions
        - graph attribute documents: annotated documents, canonical JSON
        - node attribute references: documents and pointers the node holds
        schemas and documents select the graph attributes to rewrite.
        """
        def write(attributes: Dict[str, Any], key: str, value: Any) -> None:
            if journal is None:
                attributes[key] = value
            else:
                self._write_attribute(attributes, key, value, journal)

        declared = [s.serialize("dict") for s in self._infrastructure.schemas] if schemas else []
        if declared:
            write(self._graph.graph, "schemas", declared)
        if documents and self._documents:
            write(
                self._graph.graph,
                "documents",
                [
                    {"name": name, "namespace": ns, "value": canonical}
                    for name, (ns, _, canonical) in sorted(self._documents.items())
                ],
            )
        for node in nodes:
            write(
                self._graph.nodes[node],
                "references",
                [
                    {"document": document, "pointer": pointer} if pointer else {"document": document}
                    for document, pointer in self._node_references[node]
                ],
            )

    @staticmethod
    def _stringify(v):
        """Strings pass through, dicts and lists become JSON, others str."""
        if isinstance(v, str):
            return v
        if isinstance(v, (dict, list)):
            return json.dumps(v, sort_keys=True)
        return str(v)

    def populate_infragraph_dict(self, source_graph, attr_type):
        infragraph_dict = {
            "infrastructure": self._infrastructure.serialize('dict'),
            "annotations": {}
        }

        is_full = attr_type == "full"

        def node_attrs_filter(attrs):
            # schema data is exported structurally under annotations.schemas
            return (
                (k, v) for k, v in attrs.items()
                if k not in self._SCHEMA_ATTRIBUTES
                and (is_full or k not in self._IMMUTABLE_ATTRIBUTES)
            )

        def edge_attrs_filter(attrs):
            return attrs.items() if is_full else (
                (k, v) for k, v in attrs.items()
                if k not in self._IMMUTABLE_ATTRIBUTES
            )

        annotation_nodes = []
        for node_name, node_attrs in source_graph.nodes(data=True):
            references = self._node_references.get(node_name, [])
            if not any(k not in self._SCHEMA_ATTRIBUTES for k in node_attrs) and not references:
                continue
            annotation_node = {
                "name": node_name,
                "attributes": [
                    {"attribute": k, "value": InfraGraphService._stringify(v)}
                    for k, v in node_attrs_filter(node_attrs)
                ]
            }
            if references:
                annotation_node["references"] = [
                    {"document": document, "pointer": pointer} if pointer else {"document": document}
                    for document, pointer in references
                ]
            annotation_nodes.append(annotation_node)

        # documents are user annotations and are returned for full and partial
        annotation_schemas = []
        documents_by_namespace: Dict[str, List[Dict[str, str]]] = {}
        for name, (ns, _, canonical) in sorted(self._documents.items()):
            documents_by_namespace.setdefault(ns, []).append({"name": name, "value": canonical})
        for namespace in self._schema_validators:
            if namespace in documents_by_namespace:
                annotation_schemas.append({"namespace": namespace, "documents": documents_by_namespace[namespace]})

        annotation_edges = []
        seen_links = {}
        for ep1, ep2, edge_attrs in source_graph.edges(data=True):
            if not edge_attrs:
                continue
            filtered = list(edge_attrs_filter(edge_attrs))
            annotation_edges.append({
                "ep1": ep1,
                "ep2": ep2,
                "attributes": [{"attribute": k, "value": InfraGraphService._stringify(v)} for k, v in filtered]
            })
            link_name = edge_attrs.get("link")
            if link_name and link_name not in seen_links:
                seen_links[link_name] = {
                    "name": link_name,
                    "attributes": [{"attribute": k, "value": InfraGraphService._stringify(v)} for k, v in filtered]
                }

        graph_attrs = source_graph.graph
        annotation_graph = [
            {"attribute": k, "value": InfraGraphService._stringify(v)}
            for k, v in graph_attrs.items()
            if k not in self._SCHEMA_ATTRIBUTES
            and (is_full or k not in self._IMMUTABLE_ATTRIBUTES)
        ]

        infragraph_dict["annotations"] = {
            "nodes": annotation_nodes,
            "edges": annotation_edges,
            "links": list(seen_links.values()),
            "graph": annotation_graph
        }
        if annotation_schemas:
            infragraph_dict["annotations"]["schemas"] = annotation_schemas

        return json.dumps(infragraph_dict, indent=2)

    def _split_endpoint(self, count: int, endpoint: str) -> Tuple[str, List[int]]:
        """Given an endpoint return its name and the list of resolved indices.

        - name, must be present
        - indices, resolved via `_resolve_slice_indices` (supports negative/open-ended
          slices, e.g. "", ":", "0", "0:", "0:1", ":1", ":-1")
        """
        endpoint_pieces = re.split(r"[\[\]]", endpoint)
        name = endpoint_pieces[0]
        slice_expr = endpoint_pieces[1] if len(endpoint_pieces) > 1 else ""
        indices = self._resolve_slice_indices(slice_expr, count, context=endpoint)
        return name, indices

    @staticmethod
    def get_component(device: Device, type: str) -> Component:
        """Return a component from the device that matches the type

        type: Literal[cpu, xpu, nic, custom, port, device]
        """
        for component in device.components:
            if component.choice == type:
                return component
        raise InfrastructureError(f"Device {device.name} does not have a component of type {type}")

    def get_endpoints(self, name: str, value: Optional[str] = None) -> List[str]:
        """Given an attribute name and value return all node ids that match"""
        endpoints = []
        for node, data in self._graph.nodes(data=name):
            if data is None:
                continue
            elif value is None:
                endpoints.append(node)
            elif data == value:
                endpoints.append(node)
        return endpoints

    def _build_prefix_map(self):
        """Build a prefix-to-nodes lookup map from all nodes in the graph.

        Each graph node is a dot-separated path (e.g. "dgx.0.cpu.1.port.2").
        This method indexes every prefix of that path so that a caller can
        look up all nodes that live under a given prefix without scanning the
        full node list each time.

        Example:
            Node "dgx.0.cpu.1" produces three entries:
                "dgx"         -> [..., "dgx.0.cpu.1"]
                "dgx.0"       -> [..., "dgx.0.cpu.1"]
                "dgx.0.cpu.1" -> [..., "dgx.0.cpu.1"]

        The result is stored in `self._graph_node_prefix_map` as a
        dict[str, List[str]], where each key is a prefix and the value is
        the list of fully qualified node names that share that prefix.

        This map is consumed by lookups that resolve a partial node name
        (e.g. "dgx.0") to all of its descendants in the graph.
        """

        for node in self._graph.nodes:
            parts = node.split(".")
            for i in range(1, len(parts) + 1):
                prefix = ".".join(parts[:i])
                self._graph_node_prefix_map.setdefault(prefix, []).append(node)

    def _build_link_map(self):
        """Build a lookup of link name -> list of (ep1, ep2) edge tuples.

        Lets annotate_graph resolve a link annotation to all edges sharing
        that link name in O(1) instead of scanning every edge. Stays valid
        across annotate_graph calls because annotations never add edges or
        mutate the "link" attribute (it's in _IMMUTABLE_ATTRIBUTES).
        """
        self._link_to_edges_map = {}
        for ep1, ep2, data in self._graph.edges(data=True):
            link_name = data.get("link")
            if link_name is not None:
                self._link_to_edges_map.setdefault(link_name, []).append((ep1, ep2))

    def annotate_graph(self, payload: Union[str, Annotation]):
        """Annotation the graph using the data provided in the payload"""
        if isinstance(payload, str):
            annotate_request = Annotation().deserialize(payload)
        else:
            annotate_request: Annotation = payload

        journal: _UndoJournal = []
        try:
            self._annotate_graph(annotate_request, journal)
        except BaseException:
            for undo, args in reversed(journal):
                undo(*args)
            raise

    @staticmethod
    def _write_attribute(attributes: Dict[str, Any], key: str, value: Any, journal: _UndoJournal) -> None:
        """Set an attribute and record how to restore it."""
        journal.append((InfraGraphService._restore_attribute, (attributes, key, key in attributes, attributes.get(key))))
        attributes[key] = value

    @staticmethod
    def _restore_attribute(attributes: Dict[str, Any], key: str, present: bool, old: Any) -> None:
        if present:
            attributes[key] = old
        else:
            attributes.pop(key, None)

    def _add_document(self, name: str, entry: Tuple[str, Any, str], journal: _UndoJournal) -> None:
        self._documents[name] = entry
        journal.append((self._documents.pop, (name, None)))

    def _add_references(self, node: str, references: List[Tuple[str, str]], journal: _UndoJournal) -> None:
        """Add the references that the node does not hold yet."""
        created = node not in self._node_references
        stored = self._node_references.setdefault(node, [])
        added = [r for r in references if r not in stored]
        stored.extend(added)
        journal.append((self._remove_references, (node, added, created)))

    def _remove_references(self, node: str, added: List[Tuple[str, str]], created: bool) -> None:
        stored = self._node_references[node]
        for reference in added:
            stored.remove(reference)
        if created and not stored:
            del self._node_references[node]

    def _resolve_graph_nodes(self, name: str) -> List[str]:
        """Graph nodes that a node string expands to, ValueError if absent."""
        matched: List[str] = []
        for node in self.expand_node_string(name):
            prefixed = self._graph_node_prefix_map.get(node, [])
            if not prefixed:
                raise ValueError(f"{node} not present in networkx graph")
            matched.extend(prefixed)
        return matched

    def _annotate_graph(self, annotate_request: Annotation, journal: _UndoJournal) -> None:
        with _schema_errors():
            new_documents, new_references = self._validate_schema_annotations(annotate_request)
        # resolve every node and edge endpoint before the first mutation
        resolved_nodes = [self._resolve_graph_nodes(n.name) for n in annotate_request.nodes]
        resolved_edges = [
            (self._resolve_graph_nodes(e.ep1), self._resolve_graph_nodes(e.ep2))
            for e in annotate_request.edges
        ]
        for name, entry in new_documents.items():
            self._add_document(name, entry, journal)
        for node, references in new_references.items():
            self._add_references(node, references, journal)
        # schemas change only in set_graph, documents only with new documents
        self._publish_schema_data(
            new_references, journal, schemas=False, documents=bool(new_documents)
        )

        for annotation_node, matched in zip(annotate_request.nodes, resolved_nodes):
            for attribute_kvp in annotation_node.attributes:
                if attribute_kvp.attribute in self._SCHEMA_ATTRIBUTES:
                    warnings.warn(f"Skipping reserved attribute {attribute_kvp.attribute} for {annotation_node.name}")
                elif attribute_kvp.attribute not in self._IMMUTABLE_ATTRIBUTES:
                    for n in matched:
                        self._write_attribute(self._graph.nodes[n], attribute_kvp.attribute, attribute_kvp.value, journal)
                else:
                    warnings.warn(f"Skipping immutable attribute {attribute_kvp.attribute} for {annotation_node.name}")
            
        # edges
        for annotation_edge, (source_edges, destination_edges) in zip(annotate_request.edges, resolved_edges):
            matched_edges = [
                edge
                for a, b in iterproduct(source_edges, destination_edges)
                for edge in ((a, b), (b, a))
                if self._graph.has_edge(*edge)
            ]

            for attribute_kvp in annotation_edge.attributes:
                if attribute_kvp.attribute not in self._IMMUTABLE_ATTRIBUTES:
                    for u, v in matched_edges:
                        self._write_attribute(self._graph[u][v], attribute_kvp.attribute, attribute_kvp.value, journal)
                else:
                    warnings.warn(f"Skipping immutable attribute {attribute_kvp.attribute} for edge")
        # links
        for annotation_link in annotate_request.links:
            edges_for_link = self._link_to_edges_map.get(annotation_link.name, [])
            for link_annotation in annotation_link.attributes:
                if link_annotation.attribute in self._IMMUTABLE_ATTRIBUTES:
                    warnings.warn(f"Skipping immutable attribute {link_annotation.attribute} for {annotation_link.name}")
                    continue
                for ep1, ep2 in edges_for_link:
                    self._write_attribute(self._graph[ep1][ep2], link_annotation.attribute, link_annotation.value, journal)

        # graph
        for attribute_kvp in annotate_request.graph:
            if attribute_kvp.attribute in self._IMMUTABLE_ATTRIBUTES:
                warnings.warn(f"Skipping immutable attribute {attribute_kvp.attribute} for graph")
                continue
            if attribute_kvp.attribute in self._SCHEMA_ATTRIBUTES:
                warnings.warn(f"Skipping reserved attribute {attribute_kvp.attribute} for graph")
                continue
            self._write_attribute(self._graph.graph, attribute_kvp.attribute, attribute_kvp.value, journal)

    def _validate_schema_annotations(self, annotate_request: Annotation):
        """Validate documents and node references without applying them."""
        new_documents: Dict[str, Tuple[str, Any, str]] = {}
        schema_annotations = None
        if annotate_request.schemas or any(len(n.references) for n in annotate_request.nodes):
            schema_annotations = _schema_support()
        for schema in annotate_request.schemas:
            validate = self._schema_validators.get(schema.namespace)
            if validate is None:
                raise InfrastructureError(f"Unknown schema: {schema.namespace}")
            for document in schema.documents:
                if document.name in self._documents or document.name in new_documents:
                    raise InfrastructureError(f"Duplicate document name: {document.name}")
                value = schema_annotations.decode_text(
                    document.value,
                    f"document {document.name}",
                    schema_annotations.MAX_DOCUMENT_BYTES,
                )
                validate(value)
                new_documents[document.name] = (schema.namespace, value, schema_annotations.canonical_json(value))

        new_references: Dict[str, List[Tuple[str, str]]] = {}
        for annotation_node in annotate_request.nodes:
            if len(annotation_node.references) == 0:
                continue
            matched = set(self._resolve_graph_nodes(annotation_node.name))
            for reference in annotation_node.references:
                entry = self._documents.get(reference.document) or new_documents.get(reference.document)
                if entry is None:
                    raise InfrastructureError(f"Unknown document: {reference.document}")
                pointer = reference.pointer or ""
                schema_annotations.resolve_pointer(entry[1], pointer)
                for node in matched:
                    refs = new_references.setdefault(node, [])
                    if (reference.document, pointer) not in refs:
                        refs.append((reference.document, pointer))
        return new_documents, new_references

    def _process_node_filter(self, node_filter: QueryRequestNode, query_response: QueryResponseFilter):
        
        has_schema_filters = len(node_filter.schema_filters) > 0
        if (node_filter.node_identifiers is None or len(node_filter.node_identifiers) == 0) and (node_filter.attribute_filters is None or len(node_filter.attribute_filters.attributes) == 0) and not has_schema_filters:
            return

        # validate the schema filters before any result is produced
        schema_annotations = _schema_support() if has_schema_filters else None
        for schema_filter in node_filter.schema_filters:
            if schema_filter.schema not in self._schema_validators:
                raise InfrastructureError(f"Unknown schema: {schema_filter.schema}")
            with _schema_errors():
                schema_annotations.validate_jsonpath(schema_filter.path)

        node_filter_result = query_response.nodes.add(name=node_filter.name)

        request_node_identifiers = []
        if node_filter.node_identifiers is None or len(node_filter.node_identifiers) == 0:
            request_node_identifiers = list(self._graph)
        else:
            for request_nodes in node_filter.node_identifiers:  
                expanded_nodes = self.expand_node_string(request_nodes)
        
                for node in expanded_nodes:
                    list_from_prefix_map = self._graph_node_prefix_map.get(node, [])
                    if list_from_prefix_map: 
                        request_node_identifiers.extend(list_from_prefix_map)
                    else:
                        warnings.warn(f"{node} not present in networx graph")
        
        # nodes that matched a schema filter and the references that matched
        matched_references: Dict[str, List[Tuple[str, str, str]]] = {}
        if has_schema_filters:
            with _schema_errors():
                request_node_identifiers = [
                    node
                    for node in dict.fromkeys(request_node_identifiers)
                    if self._match_schema_filters(node, node_filter.schema_filters, matched_references)
                ]

        # check for attributes here
        if len(node_filter.attribute_filters.attributes) == 0:
            # all attributes
            for node in request_node_identifiers:
                query_response_node = node_filter_result.nodes.add(name=node)
                self._add_response_references(query_response_node, matched_references.get(node, []))
                # return all attributes
                if node in self._graph:
                    attrs = self._graph.nodes[node]
                    for k, v in attrs.items():
                        query_response_node.attributes.add(attribute=k, value=InfraGraphService._stringify(v))
                else:
                    warnings.warn(f"{node} not present in networx graph")
        else:
            # match that specific attribute for every node
            attribute_map = {}
            logic = node_filter.attribute_filters.logic
            attribute_map = {}
            for attribute in node_filter.attribute_filters.attributes:
                attribute_map[attribute.attribute] = attribute.value

            for node in request_node_identifiers:
                # get attrs:
                attrs = self._get_networkx_node_attrs(node)
                attribute_match = InfraGraphService._match_attrs(attrs, attribute_map, logic)
                if len(attribute_match) > 0:
                    query_response_node = node_filter_result.nodes.add(name=node)
                    self._add_response_references(query_response_node, matched_references.get(node, []))
                    # add those specific nodes?
                    for k, v in attribute_match.items():
                        query_response_node.attributes.add(attribute=k, value=InfraGraphService._stringify(v))

    def _match_schema_filters(self, node, schema_filters, matched_references) -> bool:
        """True if every schema filter holds for the node, the references that
        satisfied a filter are recorded in matched_references."""
        schema_annotations = _schema_support()
        references = self._node_references.get(node, [])
        found: List[Tuple[str, str, str]] = []
        for schema_filter in schema_filters:
            satisfied = False
            for document, pointer in references:
                namespace, value, _ = self._documents[document]
                if namespace != schema_filter.schema:
                    continue
                element = schema_annotations.resolve_pointer(value, pointer)
                if schema_annotations.jsonpath_selects(schema_filter.path, element):
                    satisfied = True
                    if (namespace, document, pointer) not in found:
                        found.append((namespace, document, pointer))
            if not satisfied:
                return False
        matched_references[node] = found
        return True

    @staticmethod
    def _add_response_references(response_node, references) -> None:
        for namespace, document, pointer in references:
            reference = response_node.references.add(schema=namespace, document=document)
            if pointer:
                reference.pointer = pointer

    def _process_edge_filter(self, edge_filter: QueryRequestEdge, query_response: QueryResponseFilter):
        
        if (edge_filter.endpoints is None or len(edge_filter.endpoints) == 0) and (edge_filter.attribute_filters is None or len(edge_filter.attribute_filters.attributes) == 0):
            return

        edge_filter_result = query_response.edges.add(name=edge_filter.name)

        request_edge_identifiers = []
        if edge_filter.endpoints is None or len(edge_filter.endpoints) == 0:
            request_edge_identifiers = list(self._graph.edges)
        else:
            for endpoints in edge_filter.endpoints:  
                expanded_source_edges = self.expand_node_string(endpoints.ep1)
                expanded_destination_edges = self.expand_node_string(endpoints.ep2)
                # expand it further
                # get the expanded source edges
                source_edges= []
                for edge_node in expanded_source_edges:
                    list_from_prefix_map = self._graph_node_prefix_map.get(edge_node, [])
                    if list_from_prefix_map: 
                        source_edges.extend(list_from_prefix_map)
                    else:
                        warnings.warn(f"{edge_node} not present in networx graph") 
                # get the expanded destination edges
                destination_edges = []
                for edge_node in expanded_destination_edges:
                    list_from_prefix_map = self._graph_node_prefix_map.get(edge_node, [])
                    if list_from_prefix_map: 
                        destination_edges.extend(list_from_prefix_map)
                    else:
                        warnings.warn(f"{edge_node} not present in networx graph")    
                            
                request_edge_identifiers = [
                    edge
                    for a, b in iterproduct(source_edges, destination_edges)
                    for edge in ((a, b), (b, a))
                    if self._graph.has_edge(*edge)
                ]
        
        # check for attributes here
        if edge_filter.attribute_filters is None or len(edge_filter.attribute_filters.attributes) == 0:
            # all attributes
            for endpoints in request_edge_identifiers:
                # return all attributes
                if (endpoints[0], endpoints[1]) in self._graph.edges:
                    query_response_edge = edge_filter_result.edges.add(ep1=endpoints[0], ep2=endpoints[1])
                    attrs = self._graph.edges[endpoints[0], endpoints[1]]
                    for k, v in attrs.items():
                        query_response_edge.attributes.add(attribute=k, value=InfraGraphService._stringify(v))
                else:
                    warnings.warn(f"{endpoints[0]} and {endpoints[1]} not present in networx graph")
        else:
            # match that specific attribute for every node
            attribute_map = {}
            logic = edge_filter.attribute_filters.logic
            attribute_map = {}
            for attribute in edge_filter.attribute_filters.attributes:
                attribute_map[attribute.attribute] = attribute.value

            for endpoints in request_edge_identifiers:
                # return all attributes
                if (endpoints[0], endpoints[1]) in self._graph.edges:
                    attrs = self._graph.edges[endpoints[0], endpoints[1]]
                    attribute_match = InfraGraphService._match_attrs(attrs, attribute_map, logic)
                    if len(attribute_match) > 0:
                        query_response_edge = edge_filter_result.edges.add(ep1=endpoints[0], ep2=endpoints[1])
                        # add those specific nodes?
                        for k, v in attribute_match.items():
                            query_response_edge.attributes.add(attribute=k, value=InfraGraphService._stringify(v))

    @staticmethod
    def _validate_unique_filter_names(filters, filter_type: str):
        seen_names = set()
        for filter_item in filters:
            if not filter_item.name:
                raise InfrastructureError(f"{filter_type} name is mandatory")
            if filter_item.name in seen_names:
                raise InfrastructureError(f"Duplicate {filter_type} name: {filter_item.name}")
            seen_names.add(filter_item.name)

    def query_graph(self, payload: Union[str, QueryRequest]) -> QueryResponse:
        """Query the graph"""
        if isinstance(payload, str):
            query_request = QueryRequest().deserialize(payload)
        else:
            query_request: QueryRequest = payload

        query_response = QueryResponse()
        
        if query_request.choice == "shortest_path_query":
            if query_request.shortest_path_query.source not in self._graph:
                raise InfrastructureError(f"Queried source node does not exist in graph {query_request.shortest_path_query.source}")
            if query_request.shortest_path_query.destination not in self._graph:
                raise InfrastructureError(f"Queried destination node does not exist in graph {query_request.shortest_path_query.destination}")

            path = networkx.shortest_path(self._graph, query_request.shortest_path_query.source, query_request.shortest_path_query.destination)
            for p in path:
                # add all the nodes in sequence
                query_response.shortest_path_query.nodes.add(p)
            return query_response

        else:
            InfraGraphService._validate_unique_filter_names(query_request.attribute_query.node_filters, "node_filter")
            InfraGraphService._validate_unique_filter_names(query_request.attribute_query.edge_filters, "edge_filter")

            filter_response = query_response.attribute_query
            for node_filter in query_request.attribute_query.node_filters:
                self._process_node_filter(node_filter=node_filter, query_response=filter_response)

            for edge_filter in query_request.attribute_query.edge_filters:
                self._process_edge_filter(edge_filter=edge_filter, query_response=filter_response)

            # match that specific attribute for every node
            if query_request.attribute_query.graph_filter.attributes is not None:
                attribute_map = {}
                logic = query_request.attribute_query.graph_filter.logic
                attribute_map = {}
                for attribute in query_request.attribute_query.graph_filter.attributes:
                    attribute_map[attribute.attribute] = attribute.value

                attribute_match = InfraGraphService._match_attrs(self._graph.graph, attribute_map, logic)
                if len(attribute_match) > 0:
                    # add those specific attributes
                    for k, v in attribute_match.items():
                        filter_response.graph.add(attribute=k, value=InfraGraphService._stringify(v))

            return query_response

    def _get_networkx_node_attrs(self, node):
        if node not in self._graph:
            raise ValueError(f"Node '{node}' does not exist.")
        return self._graph.nodes[node] 

    def _get_networkx_edge_attrs(self, ep1, ep2):
        if not self._graph.has_edge(ep1, ep2):
            raise ValueError(f"Edge ({ep1}, {ep2}) does not exist.")
        return self._graph.edges[ep1, ep2]

    @staticmethod
    def _match_attrs(master_dict, query_dict, logic="and", case_sensitive=False):

        def value_matches(master_value, query_value):
            if master_value is None:
                return False
            master = InfraGraphService._stringify(master_value)
            query = str(query_value)
            master = master.lower()
            query = query.lower()
            return query in master

        matched = {}

        for key, query_value in query_dict.items():
            if key not in master_dict:
                continue
            if value_matches(master_dict[key], query_value):
                matched[key] = master_dict[key]

        if logic == "and":
            return matched if len(matched) == len(query_dict) else {}
        return matched