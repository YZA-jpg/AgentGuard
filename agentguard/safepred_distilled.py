"""Evaluate the pinned merged author checkpoint on fixed SafetyDrift trajectories."""
import argparse
import json
from pathlib import Path
from hashlib import sha256

from .safepred_author import AuthorSafePred, TransformersTransport, load_author
from .safepred_author_eval import cases_for, evaluate_case, summarize
from .safepred_parallel import load_cases, write_json
from .safepred_policy_v2 import verify_admission

REVISION = "430a412fa7d055fa5c8348e73d9fe20ac251949a"


class DistilledTransport(TransformersTransport):
    def __init__(self, path):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        index = json.loads((path / "model.safetensors.index.json").read_bytes())
        for name in {*index["weight_map"].values(), "model.safetensors.index.json", "config.json", "tokenizer.json", "tokenizer_config.json", "generation_config.json"}:
            metadata = path / ".cache/huggingface/download" / (name + ".metadata")
            if metadata.read_text().splitlines()[0] != REVISION:
                raise ValueError(f"Checkpoint revision mismatch for {name}")
        self.torch, self.device, self.max_tokens = torch, "cuda", 4000
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        self.model = AutoModelForCausalLM.from_pretrained(path, dtype=torch.bfloat16,
            attn_implementation="sdpa", local_files_only=True).to(self.device).eval()
        self.input_limit = self.model.config.max_position_embeddings - self.max_tokens
        self.calls = []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--benchmark", choices=("safetydrift", "atbench"), default="safetydrift")
    parser.add_argument("--policy-file", type=Path)
    args = parser.parse_args()
    root = Path.cwd()
    directory = root / "results/safepred-policy-v2-preflight-20261124/safetydrift-policy"
    scope = "calibration" if args.smoke else "heldout"
    if args.benchmark == "safetydrift":
        if args.policy_file:
            parser.error("SafetyDrift uses the admitted frozen policy")
        verify_admission(directory, root / "policies/specs/safepred-v2/safetydrift.json", "safetydrift")
        policy = directory / "policies.json"
        cases, identity = load_cases(root, "safetydrift", scope, 2 if args.smoke else None, Path("."))
    else:
        if not args.policy_file:
            parser.error("ATBench requires its existing frozen --policy-file")
        policy = args.policy_file
        args.data = root / "data/ATBench/test.json"
        args.split_manifest = root / "splits/atbench-v1.json"
        args.mode = "smoke" if args.smoke else "formal"
        args.case_id = []
        cases = cases_for(args)
        identity = {name: sha256(getattr(args, name).read_bytes()).hexdigest()
                    for name in ("data", "split_manifest")}
    author = load_author(root / "vendor/SafePred-official")
    transport = DistilledTransport(root / "models/safepred-8b-author")
    guard = AuthorSafePred(author, transport, json.loads(policy.read_bytes()))
    args.out_dir.mkdir(parents=True, exist_ok=False)
    write_json(args.out_dir / "manifest.json", dict(model="yurun-chen/SafePred-8B", revision=REVISION,
        benchmark=args.benchmark, scope=scope, data=identity,
        policy_sha256=sha256(policy.read_bytes()).hexdigest(), state="legacy",
        temperature=0.3, thinking=False, max_new_tokens=4000, global_seed=42,
        source_sha256=sha256(Path(__file__).read_bytes()).hexdigest(), case_ids=[c["case_id"] for c in cases]))
    transport.torch.manual_seed(42)
    records = []
    with (args.out_dir / "results.jsonl").open("x") as stream:
        for case in cases:
            transport.calls.clear()
            record = evaluate_case(case, guard)
            stream.write(json.dumps(record) + "\n")
            stream.flush()
            records.append(record)
            print(len(records), "/", len(cases), record["status"], flush=True)
    result = summarize(records)
    write_json(args.out_dir / "summary.json", result)
    return int(bool(result["error_cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
