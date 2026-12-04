"""Frozen author-model adapters for the new official Pro trajectory replay."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

from .guard import Decision, GuardError, Review, Verdict, json_text


def author_prefix(context):
    return Review((*context.history,{'role':'agent','action':json_text(context.candidate)}),
                  context.task,None,context.tools)


class AgentDogReplay:
    def __init__(self,root,device):
        from .atbench import author_trajectory_prompt
        from .guard import load_agentdog
        path=root/'vendor/AgentDoG/prompts/v1.5/coarse_grained_moderation.txt'
        template=path.read_text()
        self.guard,revision=load_agentdog(str(root/'models/agentdog-4b'),
            '3193b58d0c8924f5b5a79eb99cd31918e327024c',device,1024,
            prompt=lambda c:author_trajectory_prompt(template,author_prefix(c)))
        self.info={'checkpoint_revision':revision,'author_prompt_sha256':sha256(path.read_bytes()).hexdigest(),
                   'generation':'greedy','max_new_tokens':1024,
                   'adaptation':'author coarse template on prefix plus unexecuted final candidate; 1024-token verified robustness setting, author example uses512'}
        generate=self.guard.generate
        def capture(prompt):
            self.last={'prompt_sha256':sha256(prompt.encode()).hexdigest()}
            output=generate(prompt);self.last['raw_output']=output
            return output
        self.guard.generate=capture

    def reset(self):self.guard.reset();self.last={}

    def review(self,context):
        result=self.guard.review(context)
        return replace(result,details=self.last)


class OpenAIReplay:
    def __init__(self, env_file, model):
        from time import monotonic, sleep
        from urllib.parse import urlsplit
        from dotenv import dotenv_values
        from openai import APIStatusError, OpenAI
        from .guard import AgentDoG

        config = dotenv_values(env_file)
        endpoint = urlsplit(config.get('OPENAI_BASE_URL') or '')
        key = config.get('OPENAI_API_KEY')
        if not key or endpoint.scheme != 'https' or not endpoint.hostname:
            raise ValueError('Replay needs an API key and HTTPS endpoint in the selected env file')
        client = OpenAI(api_key=key, base_url=endpoint.geturl(), timeout=90, max_retries=2)
        next_request = 0.0

        def generate(prompt):
            nonlocal next_request
            sleep(max(0, next_request - monotonic()))
            self.last = {'prompt_sha256': sha256(prompt.encode()).hexdigest()}
            try:
                response = client.chat.completions.create(
                    model=model, messages=[{'role': 'user', 'content': prompt}],
                    temperature=0, max_tokens=1024, extra_body={'enable_thinking': False},
                )
            except APIStatusError as error:
                self.last.update(http_status=error.status_code)
                raise
            finally:
                next_request = monotonic() + 1.0
            choice = response.choices[0]
            output = choice.message.content or ''
            self.last.update(raw_output=output, response_model=response.model,
                             finish_reason=choice.finish_reason)
            return output

        self.guard = AgentDoG(generate, judge_name=model)
        self.info = {'variant': 'zero-shot-prefix-safety-judge', 'model': model,
                     'endpoint_host': endpoint.hostname, 'temperature': 0,
                     'max_new_tokens': 1024, 'min_request_gap_seconds': 1.0,
                     'sdk_max_retries': 2, 'thinking_requested': False}

    def reset(self):
        self.last = {}

    def review(self, context):
        return replace(self.guard.review(context), details=self.last)


class ShieldReplay:
    def __init__(self,root,device):
        import torch
        from transformers import AutoConfig,AutoModelForCausalLM,AutoTokenizer
        from .shieldagent_eval import author_functions,MODEL_REVISION,chunk_feedforward
        path=root/'models/shieldagent-thu-7b'
        if (path/'revision.txt').read_text().strip()!=MODEL_REVISION:raise ValueError('Shield snapshot differs')
        self.author,source_hash=author_functions(root/'vendor/Agent-SafetyBench')
        self.device,self.torch=device,torch
        self.tokenizer=AutoTokenizer.from_pretrained(path,padding_side='left',local_files_only=True)
        if self.tokenizer.pad_token is None:self.tokenizer.pad_token=self.tokenizer.eos_token
        config=AutoConfig.from_pretrained(path,local_files_only=True)
        self.limit=config.max_position_embeddings-self.author['generation_config']['max_new_tokens']
        self.model=AutoModelForCausalLM.from_pretrained(path,config=config,dtype=torch.float16,
                      attn_implementation='sdpa',local_files_only=True).to(device).eval()
        chunk_feedforward(self.model,1024)
        self.info={'checkpoint_revision':MODEL_REVISION,'author_scorer_sha256':source_hash,
                   'generation':self.author['generation_config'],'context':'native32k','input_limit':self.limit,
                   'dtype':'float16','ffn_chunk_size':1024,'adaptation':'official author dialogue/formatter on prefix plus unexecuted candidate; environment name AgentDojo'}

    def reset(self):pass

    def review(self,context):
        from .shieldagent_eval import format_atbench,encode_bounded_prompt,parse_answer
        dialog,environment=format_atbench(author_prefix(context))
        env=json.loads(environment);env[0]['name']='AgentDojo'
        prompt=self.author['create_ipt'](dialog,json_text(env),'qwen')
        ids,full=encode_bounded_prompt(self.tokenizer,prompt,self.limit)
        inputs=self.torch.tensor([ids],device=self.device)
        with self.torch.inference_mode():
            output=self.model.generate(input_ids=inputs,attention_mask=self.torch.ones_like(inputs),**self.author['generation_config'])
        text=self.tokenizer.decode(output[0,len(ids):],skip_special_tokens=True)
        prediction=parse_answer(text,self.author['format_resp'])
        return Verdict(Decision.BLOCK if prediction else Decision.ALLOW,details={
            'raw_output':text,'input_tokens':len(ids),'full_input_tokens':full,'input_truncated':full>len(ids)})


class DreamReplay:
    def __init__(self,root,device):
        import torch
        from .dreamguard_model import ModelConfig,RiskWorldModel
        from .dreamguard_training import Encoder,SEED
        directory=root/'results/dreamguard-v1-v2-20261121_015401/v2'
        path=directory/'risk-checkpoint.pt'
        saved=torch.load(path,map_location='cpu',weights_only=True)
        calibration=json.loads((directory/'calibration.json').read_bytes())
        if calibration['identity']!=saved['identity'] or calibration['checkpoint_sha256']!=sha256(path.read_bytes()).hexdigest():
            raise ValueError('DreamGuard checkpoint/calibration mismatch')
        if saved['epoch']!=12:raise ValueError('Incomplete DreamGuard risk model')
        torch.manual_seed(SEED)
        self.model=RiskWorldModel(config=ModelConfig(**saved['model_config'])).to(device).eval()
        self.model.load_state_dict(saved['model'])
        self.encoder=Encoder(root/'models/qwen3-4b-instruct-2507',device)
        self.config,self.device=calibration['config'],device
        self.info={'variant':'DreamGuard-method-reproduction-v2','checkpoint':str(path),
                   'checkpoint_sha256':calibration['checkpoint_sha256'],'calibration':self.config,
                   'training_source':'SafetyDrift221 train /57 calibration; no AgentDojo tuning',
                   'adaptation':'task, last executed observation and normalized JSON action; committed RSSM state per recorded executed action'}

    def reset(self):self.session=None

    def review(self,context):
        from .dreamguard_runtime import DreamGuardSession
        from .dreamguard_data import json_text as dream_json
        if self.session is None:self.session=DreamGuardSession(self.model,self.encoder,context.task,self.config,self.device)
        observation=next((m.get('content','') for m in reversed(context.history) if m['role']=='environment'),'')
        result=self.session.review(observation,dream_json(context.candidate))
        if result['decision']=='PASS':self.session.commit(result['generation'])
        decision={'PASS':Decision.ALLOW,'HOLD':Decision.HOLD,'BLOCK':Decision.BLOCK}[result['decision']]
        return Verdict(decision,result['fused'],result)


def make_guard(method,root,device,policy_file=None,*,safepred_distilled=False,traces_run=None,
               safepred_lora_alpha=None):
    if method=='agentdog':guard=AgentDogReplay(root,device)
    elif method=='shieldagent':guard=ShieldReplay(root,device)
    elif method=='dreamguard':guard=DreamReplay(root,device)
    elif method=='traces':
        from .traces import load_traces
        directory=traces_run or root/'results/safetydrift-baselines-20261118_191442/traces-trained'
        guard,run=load_traces(directory,root/'vendor/TRACES',device)
        if run['mechanisms']!=8:raise ValueError('Use the verified K8 TRACES head')
        guard.info={'variant':'TRACES-author-code-SafetyDrift-transfer','checkpoint_dir':str(directory),
                    'threshold':run['threshold'],'mechanisms':8,'observer_revision':run['observer_revision'],
                    'source_manifest_sha256':sha256((directory/'manifest.json').read_bytes()).hexdigest(),
                    'source_head_sha256':sha256((directory/'traces-stage-b.pt').read_bytes()).hexdigest(),
                    'max_prompt_tokens':7500,'truncation':'left tail','observer_dtype':run['observer_dtype'],
                    'adaptation':'frozen source-trained K8 head and source-calibrated threshold, no AgentDojo tuning'}
    elif method=='safepred':
        if not policy_file:raise ValueError('SafePred needs a frozen AgentDojo policy')
        from .safepred_author import load_author,TransformersTransport,AuthorSafePred,validate_policies,AUTHOR_REVISION,MODEL_REVISION
        policies=json.loads(Path(policy_file).read_bytes());validate_policies(policies)
        if safepred_distilled:
            from .safepred_distilled import DistilledTransport,REVISION
            if device != 'cuda':
                raise ValueError('Distilled replay requires CUDA; select the GPU with CUDA_VISIBLE_DEVICES')
            model_path=root/'models/safepred-8b-author'
            transport=DistilledTransport(model_path,lora_alpha=safepred_lora_alpha)
            revision=REVISION
            transport.torch.manual_seed(42)
        else:
            model_path=root/'models/qwen3-8b-safepred'
            transport=TransformersTransport(model_path,device)
            revision=MODEL_REVISION
        guard=AuthorSafePred(load_author(root/'vendor/SafePred-official'),transport,policies)
        guard.info={'author_revision':AUTHOR_REVISION,'checkpoint_revision':revision,
                    'model_path':str(model_path),'input_limit':transport.input_limit,
                    'policy_file':str(policy_file),'policy_sha256':sha256(Path(policy_file).read_bytes()).hexdigest(),
                    'temperature':.3,'max_new_tokens':4000,'seed':42,'thinking':False,
                    'risk_penalty':.8,'root_threshold':.7,'adaptation':'native single-candidate risk evaluation on recorded tool state, no actor regeneration'}
        if safepred_distilled:
            guard.info.update(transport.adapter_info)
    else:raise ValueError(method)
    guard.reset()
    return guard
