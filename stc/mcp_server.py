import json
import sys

from .corpus import Corpus, ROOT
from .pipeline import Pipeline, validate_outputs
from .store import Store


def schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


STRING = {"type": "string"}
TOOLS = [
    {"name": "retrieve_evidence", "description": "Retrieve dated evidence for an existing brief.", "inputSchema": schema({"brief_id": STRING, "query": STRING}, ["brief_id", "query"])},
    {"name": "generate_campaign", "description": "Create a draft. Does not approve or publish.", "inputSchema": schema({"brief_id": STRING}, ["brief_id"])},
    {"name": "validate_campaign", "description": "Inspect deterministic checks. Human source review remains in the workbench.", "inputSchema": schema({"campaign_id": STRING}, ["campaign_id"])},
    {"name": "schedule_approved", "description": "Schedule an already approved exact version for mock delivery.", "inputSchema": schema({"campaign_id": STRING, "version": {"type": "integer"}}, ["campaign_id", "version"])},
    {"name": "get_metrics", "description": "Read imported, platform-specific metric definitions and observations.", "inputSchema": schema({"campaign_id": STRING}, ["campaign_id"])},
]


class Protocol:
    def __init__(self, corpus, store):
        self.corpus, self.store, self.pipeline = corpus, store, Pipeline(corpus)
        self.state = "uninitialized"

    def handle(self, message):
        mid = message.get("id") if isinstance(message, dict) else None
        try:
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                raise ValueError("Invalid JSON-RPC request")
            method, params = message["method"], message.get("params", {})
            if method == "notifications/initialized":
                if self.state == "initialize-requested":
                    self.state = "ready"
                return None
            if mid is None:
                return None
            if method == "initialize":
                if not isinstance(params, dict):
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params"}}
                self.state = "initialize-requested"
                result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "signal-to-campaign", "version": "1.0.0"}, "capabilities": {"tools": {}}}
            elif method == "ping":
                result = {}
            elif self.state != "ready":
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": "Initialize the session first"}}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params"}}
                try:
                    result = self.call(params["name"], params.get("arguments", {}))
                    result = {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}
                except (ValueError, KeyError, StopIteration, TypeError) as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except (ValueError, KeyError, TypeError):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32600, "message": "Invalid request"}}

    def call(self, name, arguments):
        tool = next((t for t in TOOLS if t["name"] == name), None)
        if tool is None:
            raise ValueError("Unknown tool")
        spec = tool["inputSchema"]
        if not isinstance(arguments, dict) or set(arguments) - set(spec["properties"]) or not all(k in arguments for k in spec["required"]):
            raise ValueError("Invalid tool arguments")
        for key, value in arguments.items():
            expected = str if spec["properties"][key]["type"] == "string" else int
            if type(value) is not expected:
                raise ValueError("Invalid argument type")
        if name == "retrieve_evidence":
            brief = self.corpus.brief(arguments["brief_id"])
            return self.pipeline.retriever.retrieve(arguments["query"], self.corpus.packet(brief))
        if name == "generate_campaign":
            return self.store.add(self.pipeline.run(arguments["brief_id"]))
        campaign = self.store.get(arguments["campaign_id"])
        if name == "validate_campaign":
            return validate_outputs(campaign["outputs"], campaign["brief"], campaign["facts"])
        if name == "schedule_approved":
            return self.store.mutate(campaign["id"], arguments["version"], "schedule")
        return self.store.metrics(campaign["id"])


def main():
    protocol = Protocol(Corpus(), Store(ROOT / "runtime" / "campaigns.sqlite3"))
    for line in sys.stdin:
        if len(line) > 1_000_000:
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Request too large"}}), flush=True)
            continue
        try:
            response = protocol.handle(json.loads(line))
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
