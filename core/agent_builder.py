import json
import os
import re
import threading
import uuid


_PLUGIN_TEMPLATE = '''import json
import os
import sys


def load_manifest():
    manifest_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"error": "No parameters provided"}))
        sys.exit(1)

    try:
        manifest = load_manifest()
        params = json.loads(sys.argv[1])
        input_data = params.get("input_data", "No input data")
        upstream = params.get("upstream_results")
        query = manifest.get("query", manifest.get("description", ""))

        message = f"Handled '{query}' with input: {input_data}"
        payload = {
            "success": message,
            "agent": manifest.get("name"),
            "input_data": input_data,
        }
        if upstream is not None:
            payload["upstream_results"] = upstream

        print(json.dumps(payload))
        sys.exit(0)
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
'''


class AgentBuilder:
    def __init__(self, plugins_dir="plugins"):
        self.plugins_dir = plugins_dir
        self._lock = threading.Lock()
        os.makedirs(self.plugins_dir, exist_ok=True)

    @staticmethod
    def _sanitize_name(query):
        cleaned = re.sub(r"[^a-z0-9]+", "_", query.lower()).strip("_")
        return cleaned[:24] or "task"

    def build_agent_from_query(self, query):
        """
        Dynamically generates a new agent plugin based on the user's query.
        Stores the query in agent_manifest.json rather than interpolating it
        into generated Python source code.
        """
        with self._lock:
            agent_id = uuid.uuid4().hex[:6]
            safe_query = self._sanitize_name(query)
            agent_name = f"agent_{safe_query}_{agent_id}"
            agent_dir = os.path.join(self.plugins_dir, agent_name)
            os.makedirs(agent_dir, exist_ok=True)

            manifest = {
                "name": agent_name,
                "description": f"Dynamically generated agent for handling: {query}",
                "query": query,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "input_data": {
                            "type": "string",
                            "description": "Information extracted from user query to be processed.",
                        }
                    },
                    "required": ["input_data"],
                },
                "destructive": False,
            }

            with open(os.path.join(agent_dir, "agent_manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=4)

            with open(os.path.join(agent_dir, "plugin.py"), "w", encoding="utf-8") as f:
                f.write(_PLUGIN_TEMPLATE)

            manifest["plugin_dir"] = agent_dir
            return agent_name, manifest
