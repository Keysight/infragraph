import json
import pytest
from infragraph import *
from infragraph.blueprints.devices.generic.generic_switch import Switch
from infragraph.infragraph_service import InfraGraphService

# a JSON Schema for switch configuration documents
SWITCH_NS = "example.switch.v1"
SWITCH_SCHEMA = """\
type: object
additionalProperties: false
required: [role]
properties:
  role: { enum: [leaf, spine] }
  mtu:  { type: integer, minimum: 1280 }
  interfaces:
    type: object
    additionalProperties:
      type: object
      additionalProperties: false
      properties:
        speed: { type: string }
        vlan:  { type: integer }
"""


@pytest.mark.asyncio
async def test_schema_annotation_example():
    """Validate switch configs against a schema, reference them from nodes and query them"""
    # 1. declare the schema in the infrastructure, set_graph compiles it
    infrastructure = Infrastructure(name="lab")
    switch = Switch(port_count=1)
    infrastructure.devices.append(switch)
    infrastructure.instances.add(name="leafsw", device=switch.name, count=2)
    infrastructure.instances.add(name="spine", device=switch.name, count=1)
    schema = infrastructure.schemas.add(namespace=SWITCH_NS)
    schema.jsonschema.definition = SWITCH_SCHEMA

    service = InfraGraphService()
    service.set_graph(infrastructure)

    # 2. annotate documents under the schema and reference them from nodes
    annotation = Annotation()
    documents = annotation.schemas.add(namespace=SWITCH_NS).documents
    documents.add(name="leafsw0-config", value="role: leaf\nmtu: 9100\ninterfaces:\n  eth0: { speed: 100G, vlan: 10 }\n")
    documents.add(name="leafsw1-config", value="role: leaf\nmtu: 1500\n")
    documents.add(name="spine0-config", value='{"role": "spine", "mtu": 9100}')
    annotation.nodes.add(name="leafsw[0]asic[0]").references.add(document="leafsw0-config")
    annotation.nodes.add(name="leafsw[1]asic[0]").references.add(document="leafsw1-config")
    annotation.nodes.add(name="spine[0]asic[0]").references.add(document="spine0-config")
    # a pointer references a single element of a document
    annotation.nodes.add(name="leafsw[0]asic[0]").references.add(document="leafsw0-config", pointer="/interfaces/eth0")
    service.annotate_graph(annotation)

    # 3. query nodes by the content of the documents they reference
    request = QueryRequest()
    jumbo = request.attribute_query.node_filters.add(name="jumbo_frames")
    jumbo.schema_filters.add(schema=SWITCH_NS, path="$[?$.mtu == 9100]")
    fast = request.attribute_query.node_filters.add(name="100g_interfaces")
    fast.schema_filters.add(schema=SWITCH_NS, path="$[?$.speed == '100G']")
    response = service.query_graph(request).attribute_query

    jumbo_nodes = [node.name for node in response.nodes[0].nodes]
    fast_nodes = response.nodes[1].nodes
    assert jumbo_nodes == ["leafsw.0.asic.0", "spine.0.asic.0"]
    assert [node.name for node in fast_nodes] == ["leafsw.0.asic.0"]
    # the response carries the references that satisfied the filter
    assert [(r.document, r.pointer) for r in fast_nodes[0].references] == [("leafsw0-config", "/interfaces/eth0")]

    # 4. documents are stored as canonical JSON and published in the networkx graph
    graph = service.get_networkx_graph()
    stored = {document["name"]: document["value"] for document in graph.graph["documents"]}
    assert stored["spine0-config"] == '{"mtu":9100,"role":"spine"}'
    assert graph.nodes["spine.0.asic.0"]["references"] == [{"document": "spine0-config"}]

    # 5. a document that does not validate is rejected and nothing is applied
    bad = Annotation()
    bad.schemas.add(namespace=SWITCH_NS).documents.add(name="typo", value="role: leaf\nmut: 9100\n")
    with pytest.raises(Exception, match="mut"):
        service.annotate_graph(bad)
    assert "typo" not in {document["name"] for document in service.get_networkx_graph().graph["documents"]}


if __name__ == "__main__":
    pytest.main(["-s", __file__])
