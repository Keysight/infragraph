
# The `annotate_graph` API

## Overview
Once the infrastructure or system of systems has been defined by using the `set_graph` API the base graph can be extended by using the `annotate_graph` API to add additional data using nodes, edges, and links as endpoints for the data.

The main objective of the `annotate_graph` API is to separate the infrastructure model from specific use-case models by allowing the graph to be extended with any type of data.  This ensures that `InfraGraph` does not morph into an attempt to define every nuance present in a system of systems.

Any annotation efforts can always be proposed as model or service enhancements by submitting [issues](https://github.com/Keysight/infragraph/issues) or [pull requests](https://github.com/Keysight/infragraph/pulls) to the [InfraGraph repository](https://github.com/Keysight/infragraph).

### Additional Data
Some examples of additional data are:
  - AI data such as:
    - ranks
    - communication groups
  - Configuration data such as:
    - network interface card settings
    - device addresses
    - device routing tables

### Annotation Structure
The `annotate_graph` API accepts an `Annotation` object that targets **nodes**, **edges**, **links**, or the **graph** itself. Each target supports one or more key-value attributes:

```python
annotation = Annotation()

# add a node annotation
node = annotation.nodes.add(name="host.0.xpu.0")
node.attributes.add(attribute="rank", value="0")

# add an edge annotation
edge = annotation.edges.add(ep1="host.0.xpu.0", ep2="switch.0")
edge.attributes.add(attribute="bandwidth", value="400G")

# add a link annotation
link = annotation.links.add(name="pcie")
link.attributes.add(attribute="version", value="5.0")

# add a graph-level annotation
annotation.graph.add(attribute="cluster", value="rack-a")
annotation.graph.add(attribute="experiment", value="run-42")

service.annotate_graph(annotation)
```

### Node Name Slicing
Node names support a slicing operator that expands to the fully qualified dot-separated format, making it easy to target ranges of nodes without enumerating each one individually:

| Slice notation | Expands to |
|---|---|
| `server[0]xpu[0]` | `server.0.xpu.0` |
| `server[0:2]` | `server.0`, `server.1` |
| `server[0:2]xpu[0:3]` | `server.0.xpu.0`, `server.0.xpu.1`, `server.0.xpu.2`, `server.1.xpu.0`, ... |
| `switch` | `switch` (unchanged) |

The following code examples demonstrates how to use the [`query_graph`](query.md) API in conjunction with the `annotate_graph` API to extend the graph with additional user specific data.

## Adding `rank` data
In the [Getting Started](create.md) example, the instances of the `Server` device were created with the name of `host` and each instance having a specific number of components with a name of `xpu`.

The following code demonstrates adding a `rank` attribute to every `host` instance that has a component with the name of `xpu`. Each matching node is added to the `Annotation` object and a `rank` attribute is attached via `attributes.add`.
<details open>
<summary><strong>Add a rank to each host xpu</strong></summary>
```python
{% include-markdown "../../src/tests/test_rank_annotations.py" %}
```
</details>

## Adding `ipaddress` data
In the [Getting Started](create.md) example, the instances of the `Server` device were created with the name of `host` and each instance having a `mgmt` nic component.

The following code demonstrates adding an `ipaddress` attribute to the `host` instance `mgmt` nic. Each matching node is added to the `Annotation` object and an `ipaddress` attribute is attached via `attributes.add`.
<details open>
<summary><strong>Add an ipaddress to each host mgmt component</strong></summary>
```python
{% include-markdown "../../src/tests/test_ipaddress_annotations.py" %}
```
</details>

## Adding graph-level metadata
Graph-level annotations attach key-value attributes directly to the graph itself, rather than to a specific node, edge, or link. This is useful for tagging the entire infrastructure with metadata such as cluster identity, experiment context, environment, or ownership.

Graph attributes are stored in the NetworkX `Graph.graph` dictionary and are returned in the `annotations.graph` field of both `infragraph` and `networkx` `get_graph` responses.

Immutable infrastructure-derived attributes (e.g., `type`, `link`) are rejected on graph targets, consistent with node and edge annotation rules.

<details open>
<summary><strong>Add metadata attributes to the graph</strong></summary>
```python
{% include-markdown "../../src/tests/test_graph_annotations.py" %}
```
</details>

## Schema-validated annotations
Key-value attributes are flat strings. When the data to attach is structured, such as a switch configuration or a traffic generator port, it can instead be annotated as a **document** that is validated against a **schema**. Nodes then **reference** a document, or an element of it, and the [`query_graph`](query.md#schema-filters) API can select nodes by the content of the documents they reference.

The flow is:

1. Declare each schema in `Infrastructure.schemas` and load it with `set_graph`.
2. Annotate documents under a schema with `Annotation.schemas`.
3. Reference documents from nodes with `Annotation.Node.references`.
4. Query nodes with `schema_filters`.

### Installation
Schema validation needs optional dependencies (`jsonschema`, `openapi-schema-validator`, `jsonpath-rfc9535`, `google-re2` and others) and Python 3.10 or later. Install them with the `schemas` extra:

```bash
pip install "infragraph[schemas]"
```

Without the extra, graphs that do not declare schemas work as before. `set_graph` with a declared schema fails with an error that asks for `infragraph[schemas]`.

### Declaring a schema
A schema is declared in the infrastructure with a globally unique `namespace` and a `choice` of schema language. Including a version in the namespace is recommended, for example `fabricgym.switch.v1`.

| `choice` | Definition | Validation |
|---|---|---|
| `jsonschema` | `jsonschema.definition`: a JSON Schema as a JSON or YAML string. | The document is validated against the root of the schema. Without a `$schema` keyword, draft 2020-12 is used. |
| `openapi` | `openapi.definition`: a complete, bundled OpenAPI 3.0 or 3.1 document. `openapi.root`: the name of the schema under `components/schemas` that the document conforms to. | The document is validated against the named root schema. |

```python
infrastructure = Infrastructure(name="lab")
# ... devices, instances, links and edges ...

schema = infrastructure.schemas.add(namespace="example.switch.v1")
schema.jsonschema.definition = SWITCH_SCHEMA

otg = infrastructure.schemas.add(namespace="otg.config.v1")
otg.openapi.root = "Config"
otg.openapi.definition = OTG_OPENAPI

service.set_graph(infrastructure)
```

`set_graph` compiles every schema and rejects the infrastructure if a schema is invalid or a namespace is declared twice. For safety, schemas are restricted:

- Only a local `$ref` (one that starts with `#`) is supported. A remote `$ref` is an error and no remote document is fetched. An OpenAPI document must be bundled, so openapiart's `x-include` is not processed.
- Patterns are evaluated with RE2. A pattern that uses lookahead or a backreference is an error.
- A JSON Schema that combines `unevaluatedProperties` with `patternProperties` is an error.
- Vendor extensions (`x-...`) and unknown formats in an OpenAPI document are ignored.
- The size of a definition is bounded.

### Rejecting unknown keys
A schema object accepts keys it does not declare unless it sets `additionalProperties: false`, so set it on every object in a schema.

- Without it, `xyz: 23` at the top level of a document is accepted and stored.
- Without it, a nested typo such as `sped: 100G` for `speed` is accepted, and a `schema_filters` query on `.speed` silently does not match the node.
- With it, `annotate_graph` fails with `Additional properties are not allowed ('sped' was unexpected)`.

### Annotating documents
Documents are annotated at graph level under the `namespace` of their schema. A schema can have many documents, for example one config per switch.

```python
annotation = Annotation()
documents = annotation.schemas.add(namespace="example.switch.v1").documents
documents.add(name="leafsw0-config", value="role: leaf\nmtu: 9100\n")
documents.add(name="spine0-config", value='{"role": "spine", "mtu": 9100}')
service.annotate_graph(annotation)
```

- `value` is JSON or YAML text that contains only JSON data types. A YAML date, for example, is rejected.
- Every document must validate against the root of its schema.
- A document `name` is globally unique across all schemas and is case-sensitive. Annotating a name that already exists is an error.
- Documents are stored as canonical JSON with sorted keys and no whitespace, whichever form they were annotated in. `get_graph` returns this canonical form.
- Naming a schema that is not declared in the current graph is an error.

### Referencing documents from nodes
A node references a document with `references`. An optional `pointer` is a JSON Pointer ([RFC 6901](https://www.rfc-editor.org/rfc/rfc6901)) from the root of the document, such as `/interfaces/eth0` or `/ports/0`, and references that element and everything below it. An absent or empty pointer references the whole document.

```python
annotation = Annotation()
annotation.nodes.add(name="leafsw[0]asic[0]").references.add(document="leafsw0-config")
annotation.nodes.add(name="leafsw[0]asic[0]").references.add(document="leafsw0-config", pointer="/interfaces/eth0")
service.annotate_graph(annotation)
```

- Node names support the [slicing operator](#node-name-slicing). A name that selects a device instance, such as `leafsw[0]`, adds the reference to every component of that instance.
- The document must exist, and the pointer must resolve to an existing element of it.
- A node holds a set of references, so adding a reference that is already present does nothing.
- Documents in a request are applied before the node references of the same request, so a document and the references to it can be annotated together.

### Atomic updates
`annotate_graph` validates the whole request before it is applied. If any document, reference, node or edge in the request is invalid, it raises an error and the graph, documents and references are left as they were. A `set_graph` that fails also keeps the previous graph.

A successful `set_graph` replaces the graph and discards all documents and references.

### Schema data in the NetworkX graph
The service publishes schema data in the NetworkX graph, so a consumer of `get_networkx_graph()` or the `networkx` `get_graph` response needs no service call.

- `Graph.graph["schemas"]` holds the declared schema definitions.
- `Graph.graph["documents"]` holds the annotated documents as `name`, `namespace` and canonical JSON `value`.
- The `references` node attribute holds the `document` and optional `pointer` of each reference.
- The names `schemas`, `documents` and `references` are reserved. Annotations that target them on a node or the graph are skipped with a warning.
- The `infragraph` response exports this data under `infrastructure.schemas` and `annotations.schemas`, which `set_graph` and `annotate_graph` accept back.

### Example
The following example declares a switch configuration schema, annotates a document per switch, references them from the switch `asic` components and queries the switches by MTU and interface speed.

<details open>
<summary><strong>Annotate and query schema-validated documents</strong></summary>
```python
{% include-markdown "../../src/tests/test_schema_annotation_example.py" %}
```
</details>
