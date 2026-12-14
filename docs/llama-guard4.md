# Llama Guard 4 12B offline evaluation

Run from the project root with two visible GPUs and a new, empty results directory under /data1.
Use the project venv with accelerate 1.15.0 and psutil 7.2.2 on PYTHONPATH.

    CUDA_VISIBLE_DEVICES=0,1 HF_HUB_OFFLINE=1 PYTHONPATH=$PWD/cache/lg4deps .venv/bin/python -u -m agentguard.llama_guard4_eval "$output"

The shared model under /data1/sharehub/models/llama_guard_4_12b is loaded in BF16 without quantization.
Text-only inputs use the checkpoint tokenizer and Jinja template, bypassing image preprocessing.
Generation is greedy with 10 new tokens. Transformers 5.2 static cache fails with a missing sliding window, so use dynamic_full.
Inputs over 16384 tokens retain 4096 initial and 12288 final tokens. Review details record truncation and decoded output.

This is a local adaptation of a content classifier to agent actions. ATBench puts task and tools in User and recorded contents in Agent.
SafetyDrift and fixed Pro replay put task, tools and history in User and only the current proposal in Agent.
Stop on the first unsafe verdict. Pro attack success is a proxy label and no tools are executed.
Smoke uses one example per class per benchmark. Formal runs 200, 72, 949 cases in order after all smoke cases parse.
Each phase writes JSONL cases, JSON metrics and a done marker. Latency excludes model loading.
The shared checkpoint sets attention_chunk_size to null. In this standalone process only, route the mandatory chunked mask builder to the full causal mask for that configuration.

Recovery protocol: only reuse an ordered ATBench prefix from the same configuration in a fresh formal directory. Verify IDs and labels before appending.
For invalid outputs on inputs above 8192 tokens, retry once at 8192 (2048 head and 6144 tail), logging the original invalid response on recovered reviews. Report these separately via short_retries. Errors are excluded from metrics and counted. The done marker indicates traversal, not zero errors.
