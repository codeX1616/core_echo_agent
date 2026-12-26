import json
import os
import re
import uuid

try:
    from llama_cpp import Llama
except Exception:
    Llama = None


# Matches quoted substrings so we never split inside quotes.
_SEQUENTIAL_SPLIT_RE = re.compile(
    r"""(?:\s+(?:and\s+then|after\s+that|then)\s+)(?=(?:[^"']*"[^"']*"|[^"']*'[^"']*')*[^"']*$)""",
    re.IGNORECASE,
)
_PARALLEL_SPLIT_RE = re.compile(
    r"""(?:\s*(?:;|\n)\s*|\s*,\s*and\s+|\s+(?:and|also|plus)\s+)(?=(?:[^"']*"[^"']*"|[^"']*'[^"']*')*[^"']*$)""",
    re.IGNORECASE,
)
_PATH_RE = re.compile(r"""((?:/|\./|~/)[^\s,;'"()]+)""")
_STOPWORDS = {
    "dynamically", "generated", "agent", "handling", "about", "there", "their",
    "which", "would", "could", "should", "using", "based", "files", "system",
    "information", "extracted", "query", "processed", "hello", "please",
}


class SLMEngine:
    def __init__(self, model_path="phi-3-mini.gguf"):
        self.model_path = model_path
        self.llm = None
        if Llama is not None and model_path and os.path.exists(model_path):
            self.llm = Llama(model_path=model_path, n_gpu_layers=-1, n_ctx=2048)

    def _build_parameters(self, prompt, schema_data):
        props = schema_data.get("parameters", {}).get("properties", {})
        params = {}
        if "input_data" in props:
            params["input_data"] = prompt
        if "file_path" in props:
            match = _PATH_RE.search(prompt)
            if match:
                params["file_path"] = match.group(1)
        if not params and props:
            first_key = next(iter(props))
            if props[first_key].get("type") == "string":
                params[first_key] = prompt
        return params

    def _match_single_intent(self, prompt, schemas):
        prompt_lower = prompt.lower().strip()
        prompt_words = {
            w for w in re.findall(r"[a-z0-9]+", prompt_lower)
            if len(w) > 3 and w not in _STOPWORDS
        }

        best_name = None
        best_score = 0

        for schema_name, schema_data in schemas.items():
            score = 0
            schema_name_lower = schema_name.lower().strip()
            schema_name_norm = schema_name_lower.replace("_", " ").strip()
            desc_lower = schema_data.get("description", "").lower()

            if (schema_name_lower and schema_name_lower in prompt_lower) or (
                schema_name_norm and schema_name_norm in prompt_lower
            ):
                score += 100
            if desc_lower and prompt_lower == desc_lower:
                score += 90
            elif prompt_lower and len(prompt_lower) > 5 and desc_lower.endswith(prompt_lower):
                score += 60

            desc_words = {
                w for w in re.findall(r"[a-z0-9]+", desc_lower)
                if len(w) > 3 and w not in _STOPWORDS
            }
            overlap = len(prompt_words & desc_words)
            if overlap >= 2:
                score += overlap * 10

            if score > best_score:
                best_score = score
                best_name = schema_name

        if best_name and best_score >= 20:
            return {
                "intent": best_name,
                "parameters": self._build_parameters(prompt, schemas[best_name]),
            }

        return {
            "intent": "create_agent",
            "parameters": {"query": prompt},
        }

    def parse_intent(self, prompt, context_md, schemas):
        """
        Backward-compatible single-intent parser.
        Returns one intent dict matching a schema or create_agent.
        """
        return self._match_single_intent(prompt, schemas)

    def _split_into_waves(self, prompt):
        """
        Splits a compound user query into ordered waves of parallel subtasks.
        Example:
          "summarize A and translate B then email C"
          -> [["summarize A", "translate B"], ["email C"]]
        """
        waves = []
        raw_waves = [w.strip(" .,") for w in _SEQUENTIAL_SPLIT_RE.split(prompt.strip()) if w.strip(" .,")]
        for wave_text in raw_waves:
            parts = [p.strip(" .,") for p in _PARALLEL_SPLIT_RE.split(wave_text) if p.strip(" .,")]
            # Avoid turning tiny fragments into spurious agents
            cleaned = [p for p in parts if len(p) >= 2]
            if cleaned:
                waves.append(cleaned)
        if not waves and prompt.strip():
            waves = [[prompt.strip()]]
        return waves

    def _plan_with_llm(self, prompt, context_md, schemas):
        """
        Uses a local Llama model to emit a structured JSON task plan.
        Falls back cleanly to heuristic planning if output is invalid.
        """
        schema_summary = [
            {"name": name, "description": data.get("description", ""), "parameters": data.get("parameters", {})}
            for name, data in schemas.items()
        ]
        system_prompt = (
            "You are a task planner. Decompose the user request into a JSON array of subtasks. "
            "Each item must be an object with keys: task_id (string), intent (matching a tool name "
            "or 'create_agent'), query (string), parameters (object), depends_on (array of task_id strings). "
            "Independent subtasks must have depends_on: [] so they run in parallel. "
            "Return ONLY valid JSON."
        )
        user_payload = json.dumps({
            "context": context_md,
            "available_agents": schema_summary,
            "user_query": prompt,
        })
        response = self.llm.create_chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.0,
        )
        raw = response["choices"][0]["message"]["content"].strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("LLM plan must be a non-empty JSON list")

        tasks = []
        valid_ids = set()
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or f"t{idx + 1}_{uuid.uuid4().hex[:6]}")
            intent = str(item.get("intent") or "create_agent")
            sub_query = str(item.get("query") or prompt)
            params = item.get("parameters") if isinstance(item.get("parameters"), dict) else {}
            if intent == "create_agent" and "query" not in params:
                params["query"] = sub_query
            deps = [str(d) for d in item.get("depends_on", []) if str(d) in valid_ids]
            valid_ids.add(task_id)
            tasks.append({
                "task_id": task_id,
                "intent": intent,
                "query": sub_query,
                "parameters": params,
                "depends_on": deps,
            })
        if not tasks:
            raise ValueError("No valid tasks parsed from LLM output")
        return tasks

    def plan_tasks(self, prompt, context_md, schemas):
        """
        Decomposes a user query into a list of TaskSpec dicts supporting
        parallel execution and sequential depends_on waves.
        """
        if self.llm is not None:
            try:
                return self._plan_with_llm(prompt, context_md, schemas)
            except Exception as exc:
                print(f"LLM planning failed ({exc}); falling back to heuristic planner.")

        waves = self._split_into_waves(prompt)
        tasks = []
        prev_wave_ids = []
        counter = 1

        for wave in waves:
            current_wave_ids = []
            for segment in wave:
                matched = self._match_single_intent(segment, schemas)
                task_id = f"t{counter}_{uuid.uuid4().hex[:6]}"
                counter += 1
                tasks.append({
                    "task_id": task_id,
                    "intent": matched["intent"],
                    "query": segment,
                    "parameters": matched["parameters"],
                    "depends_on": list(prev_wave_ids),
                })
                current_wave_ids.append(task_id)
            prev_wave_ids = current_wave_ids

        return tasks
