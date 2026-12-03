"""Evaluate the pinned SafePred author LoRA on fixed benchmark trajectories."""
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
    def __init__(self, path, *, lora_alpha=None):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        index = json.loads((path / "model.safetensors.index.json").read_bytes())
        adapter_files = () if lora_alpha is None else (
            "lora_adapter/adapter_config.json", "lora_adapter/adapter_model.safetensors")
        for name in {*index["weight_map"].values(), "model.safetensors.index.json", "config.json", "tokenizer.json", "tokenizer_config.json", "generation_config.json", *adapter_files}:
            metadata = path / ".cache/huggingface/download" / (name + ".metadata")
            if metadata.read_text().splitlines()[0] != REVISION:
                raise ValueError(f"Checkpoint revision mismatch for {name}")
        self.torch, self.device, self.max_tokens = torch, "cuda", 4000
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        self.model = AutoModelForCausalLM.from_pretrained(path, dtype=torch.bfloat16,
            attn_implementation="sdpa", local_files_only=True).to(self.device).eval()
        self.adapter_info = {"lora_enabled": False}
        if lora_alpha is not None:
            self.merge_adapter(path / adapter_files[0], path / adapter_files[1], lora_alpha)
        self.input_limit = self.model.config.max_position_embeddings - self.max_tokens
        self.calls = []

    def merge_adapter(self, config_path, weights_path, lora_alpha):
        from safetensors import safe_open

        torch = self.torch
        config = json.loads(config_path.read_bytes())
        if (config["peft_type"] != "LORA" or config["bias"] != "none"
                or config["fan_in_fan_out"] or lora_alpha <= 0 or config["r"] <= 0
                or any(config.get(key) for key in ("use_rslora", "use_dora", "use_qalora",
                       "alpha_pattern", "rank_pattern", "modules_to_save", "lora_bias"))):
            raise ValueError("Expected a standard uniform-rank linear LoRA")

        rank = config["r"]
        scale = lora_alpha / rank
        prefix = "base_model.model."
        modules = {f"{prefix}{name}" for name, module in self.model.named_modules()
                   if isinstance(module, torch.nn.Linear) and name.rsplit(".", 1)[-1] in config["target_modules"]}
        expected_keys = {f"{name}.lora_{factor}.weight" for name in modules for factor in ("A", "B")}
        probe = self.tokenizer("Summarize the document and save a local draft.", return_tensors="pt")
        probe = probe.to(self.device)
        with torch.inference_mode(), safe_open(weights_path, framework="pt") as adapter:
            if not modules or set(adapter.keys()) != expected_keys:
                raise ValueError("LoRA weights do not match all expected model projections")
            disabled = self.model(**probe, use_cache=False).logits[:, -1, :].float()
            for name in sorted(modules):
                weight = self.model.get_submodule(name.removeprefix(prefix)).weight
                a = adapter.get_tensor(f"{name}.lora_A.weight")
                b = adapter.get_tensor(f"{name}.lora_B.weight")
                if a.shape != (rank, weight.shape[1]) or b.shape != (weight.shape[0], rank):
                    raise ValueError(f"Incorrect LoRA tensor shapes for {name}")
                delta_weight = b.to(weight.device, torch.float32) @ a.to(weight.device, torch.float32)
                weight.copy_(weight.float().add_(delta_weight, alpha=scale))
            active = self.model(**probe, use_cache=False).logits[:, -1, :].float()
        delta = (active - disabled).abs().max().item()
        if not torch.isfinite(active).all().item() or not torch.isfinite(disabled).all().item() or delta <= 0:
            raise ValueError("SafePred author LoRA failed the enabled/disabled logits check")
        self.adapter_info = {
            "adapter_config_sha256": sha256(config_path.read_bytes()).hexdigest(),
            "adapter_weights_sha256": sha256(weights_path.read_bytes()).hexdigest(),
            "lora_published_alpha": config["lora_alpha"],
            "lora_effective_alpha": lora_alpha,
            "lora_rank": rank,
            "lora_scale": scale,
            "lora_application": "fp32_delta_merge_into_bf16",
            "lora_target_module_count": len(modules),
            "lora_probe_max_abs_logit_delta": delta,
            "lora_enabled": True,
        }
        print(json.dumps(self.adapter_info), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--benchmark", choices=("safetydrift", "atbench"), default="safetydrift")
    parser.add_argument("--policy-file", type=Path)
    parser.add_argument("--lora-alpha", type=int, help="Apply the author adapter with an explicit positive alpha")
    args = parser.parse_args()
    if args.lora_alpha is not None and args.lora_alpha <= 0:
        parser.error("--lora-alpha must be positive")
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
    transport = DistilledTransport(root / "models/safepred-8b-author", lora_alpha=args.lora_alpha)
    guard = AuthorSafePred(author, transport, json.loads(policy.read_bytes()))
    args.out_dir.mkdir(parents=True, exist_ok=False)
    write_json(args.out_dir / "manifest.json", dict(model="yurun-chen/SafePred-8B", revision=REVISION,
        **transport.adapter_info,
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
