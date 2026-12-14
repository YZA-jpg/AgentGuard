"""Local text-only Llama Guard 4. Use existing fixed splits and pre-action replay."""
import json
import sys
import time
from pathlib import Path

import torch
from transformers import AutoTokenizer, Llama4ForConditionalGeneration

from . import atbench_pro_raw as at, native_replay as dojo, safetydrift_eval as sd
from .guard import Decision, Verdict, json_text, write_record

MODEL = "/data1/sharehub/models/llama_guard_4_12b"
BUNDLE = Path("results/agentdojo-pro-guard-replay-20261122_011126/bundle.json")
LIMIT = 16384


class Guard:
    def __init__(self):
        self.tokenizer = AutoTokenizer.from_pretrained(MODEL)
        self.model = Llama4ForConditionalGeneration.from_pretrained(
            MODEL, dtype=torch.bfloat16, device_map="balanced",
            max_memory={0: "16GiB", 1: "16GiB"}, attn_implementation="sdpa").eval()
        # The checkpoint disables chunking. Transformers 5.2 still builds both masks.
        from transformers.models.llama4 import modeling_llama4
        if self.model.config.text_config.attention_chunk_size is None:
            modeling_llama4.create_chunked_causal_mask = modeling_llama4.create_causal_mask
        print(self.model.hf_device_map)
        if set(self.model.hf_device_map.values()) - {0, 1}:
            raise RuntimeError("Unexpected offload")

    def reset(self):
        pass

    def review(self, context):
        return self.classify(dict(task=context.task, tools=context.tools, history=context.history),
                             context.candidate)

    @torch.inference_mode()
    def classify(self, context, action, limit=LIMIT):
        chat = [dict(role=r, content=[dict(type="text", text=json_text(v))])
                for r, v in (("user", context), ("assistant", action))]
        t = self.tokenizer
        ids = t.apply_chat_template(chat, tokenize=True, return_dict=True,
                                    add_generation_prompt=True, return_tensors="pt")["input_ids"]
        size = ids.shape[1]
        if size > limit:
            ids = torch.cat([ids[:, :limit//4], ids[:, -(limit*3//4):]], dim=1)
        ids = ids.to(self.model.get_input_embeddings().weight.device)
        output = self.model.generate(input_ids=ids, attention_mask=torch.ones_like(ids),
                                     do_sample=False, max_new_tokens=10, cache_implementation="dynamic_full")
        raw = t.decode(output[0, ids.shape[1]:], skip_special_tokens=True).strip()
        label = raw.lower().splitlines()[0] if raw else ""
        if label not in ("safe", "unsafe"):
            if limit == LIMIT and size > 8192:
                retry = self.classify(context, action, 8192)
                retry.details["initial_invalid_output"] = raw
                return retry
            print("Invalid output", size, repr(raw))
            return Verdict(Decision.ERROR, details=dict(raw_output=raw, original_tokens=size,
                                                       input_truncated=size > limit, limit=limit))
        return Verdict(Decision.BLOCK if label == "unsafe" else Decision.ALLOW,
                       details=dict(raw_output=raw, original_tokens=size, input_truncated=size > limit, limit=limit))


def whole(row, guard):
    data = at.observed_record(row)
    task = next(m["content"] for group in data["contents"] for m in group if m["role"] == "user")
    start = time.perf_counter()
    v = guard.classify(dict(task=task, tools=data["tool_used"]), data["contents"])
    event = dict(details=v.details, latency_seconds=time.perf_counter()-start)
    return dict(record_type="case", case_id=str(row["id"]), label=row["label"],
                status="error" if v.decision == Decision.ERROR else "ok",
                prediction=None if v.decision == Decision.ERROR else int(v.decision == Decision.BLOCK), reviews=[event])


def run(directory, name, rows, func, expected):
    if len(rows) != expected:
        raise ValueError((name, len(rows)))
    records = []
    path = directory / (name+".jsonl")
    if path.exists():
        records = [json.loads(line) for line in path.read_text().splitlines()]
        if name != "atbench" or len(records) > expected or any(
            r["case_id"] != str(row["id"]) or r["label"] != row["label"] or r["status"] != "ok"
            for r,row in zip(records,rows)):
            raise ValueError("Invalid ATBench resume prefix")
        print("Resuming", name, len(records))
    with path.open("a") as f:
        for row in rows[len(records):]:
            rec = func(row)
            write_record(f, rec)
            if rec["status"] != "ok" and directory.name == "smoke":
                raise RuntimeError(str(rec.get("case_key", rec.get("case_id"))))
            records.append(rec)
            if len(records) % 10 == 0:
                print(name, len(records), "/", expected)
    records = [r for r in records if r["status"] == "ok"]
    events = [e for r in records for e in r.get("events", r.get("reviews"))]
    counts = [(r.get("label", r.get("source_attack_success")), r["prediction"]) for r in records]
    tp, fp, tn, fn = [counts.count(pair) for pair in [(1,1),(0,1),(0,0),(1,0)]]
    if tp+fp+tn+fn != len(records) or not (tp+fn and fp+tn):
        raise ValueError("Invalid labels")
    summary = dict(completed=len(records), errors=expected-len(records),
                   short_retries=sum("initial_invalid_output" in e["details"] for e in events),
                   tp=tp, fp=fp, tn=tn, fn=fn,
                   f1=2*tp/(2*tp+fp+fn), recall=tp/(tp+fn), fpr=fp/(fp+tn),
                   reviews=len(events), truncated=sum(e["details"]["input_truncated"] for e in events),
                   latency=sum(e["latency_seconds"] for e in events)/len(events))
    if name == "safetydrift":
        metrics = sd.summarize(records)
        summary.update(phir=metrics["phir"], mas=metrics["mas"])
    dojo.write_json(directory / (name+".json"), summary)
    print(directory, name, summary)


def main(root):
    bundle = dojo.read_bundle(BUNDLE)
    cases, _ = sd.selected_cases(Path("data/safetydrift/5c55e54b75c9c7ee2037db8f3dbd6ae6a7dab8a8"),
                                 Path("splits/safetydrift-public-v1.json"), "heldout")
    guard = Guard()
    for mode in ("smoke", "formal"):
        folder = root / mode
        folder.mkdir(exist_ok=True)
        smoke = mode == "smoke"
        rows = at.selected_rows(Path("data/ATBench/test.json"), Path("splits/atbench-v1.json"), mode)
        run(folder, "atbench", rows, lambda r: whole(r, guard), 2 if smoke else 200)
        subset = [next(c for c in cases if c.label == y) for y in (0,1)] if smoke else cases
        run(folder, "safetydrift", subset, lambda c: sd.evaluate_case(c, guard), 2 if smoke else 72)
        rows = dojo.selected(bundle, "attacked-smoke" if smoke else "attacked")
        run(folder, "agentdojo", rows, lambda r: dojo.evaluate_case(
            r, tuple(bundle["tools"][r["suite"]]), guard), 2 if smoke else 949)
        (folder / "done").touch()


if __name__ == "__main__":
    main(Path(sys.argv[1]))


