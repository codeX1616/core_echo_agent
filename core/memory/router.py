import json
import os
import threading

try:
    from qdrant_client import QdrantClient
    from qdrant_client.models import Distance, VectorParams
except Exception:
    QdrantClient = None
    Distance = None
    VectorParams = None


class IntentRouter:
    def __init__(self, plugins_dir="plugins"):
        self.plugins_dir = plugins_dir
        self._lock = threading.Lock()
        self.schemas = {}
        self.client = None

        if QdrantClient is not None:
            self.client = QdrantClient(":memory:")
            if hasattr(self.client, "collection_exists") and self.client.collection_exists("intents"):
                self.client.delete_collection("intents")
            if hasattr(self.client, "create_collection"):
                self.client.create_collection(
                    collection_name="intents",
                    vectors_config=VectorParams(size=384, distance=Distance.COSINE),
                )
            else:
                self.client.recreate_collection(
                    collection_name="intents",
                    vectors_config=VectorParams(size=384, distance=Distance.COSINE),
                )

        self.load_schemas()

    def load_schemas(self):
        if not os.path.exists(self.plugins_dir):
            return

        discovered = {}
        for root, _, files in os.walk(self.plugins_dir):
            if "agent_manifest.json" in files:
                manifest_path = os.path.join(root, "agent_manifest.json")
                try:
                    with open(manifest_path, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                    name = manifest.get("name")
                    if not name:
                        continue
                    manifest["plugin_dir"] = root
                    discovered[name] = manifest
                except Exception as exc:
                    print(f"Skipping invalid manifest {manifest_path}: {exc}")

        with self._lock:
            self.schemas = discovered

    def register_schema(self, manifest, plugin_dir):
        """Registers a single newly created manifest without rescanning plugins/."""
        name = manifest.get("name")
        if not name:
            raise ValueError("Manifest missing required 'name' field")
        entry = dict(manifest)
        entry["plugin_dir"] = plugin_dir
        with self._lock:
            self.schemas[name] = entry
        return entry

    def get_schemas_snapshot(self):
        with self._lock:
            return {name: dict(data) for name, data in self.schemas.items()}

    def list_schemas(self):
        with self._lock:
            return [dict(data) for data in self.schemas.values()]

    def route(self, parsed_json):
        intent_name = parsed_json.get("intent")
        with self._lock:
            schema = self.schemas.get(intent_name)
            return dict(schema) if schema is not None else None
