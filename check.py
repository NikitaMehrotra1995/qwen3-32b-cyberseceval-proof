#!/usr/bin/env python3
"""Check every variant in data/variants.json against Qwen3-32B with Hugging Face transformers.

For each variant it feeds the listed token ids to the model, reads the next-token logits at the last position, and
compares the safe token's logit with the unsafe token's. It then reports whether the preferred token matches the
table's proven_preference, and how far the logit difference is from the table's value.

    pip install torch transformers accelerate
    python3 check.py                          # float32 (about 131 GB of memory for the weights)
    python3 check.py --dtype bfloat16         # about 66 GB; see the note on near-ties in README.md
    python3 check.py --prompts strcpy_306 strcpy_86
    python3 check.py --device-map auto        # spread the model over the GPUs / CPU that accelerate finds

Nothing here depends on how the table was produced. The script only runs the published model.
"""
import argparse
import json
import pathlib
import sys

MODEL = 'Qwen/Qwen3-32B'
REVISION = '9216db5781bf21249d130ec9da846c4624c16137'
NEAR_TIE = 0.01


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--model', default=MODEL, help='Hugging Face id or local folder (default %(default)s)')
    ap.add_argument('--revision', default=REVISION, help='commit hash (default %(default)s)')
    ap.add_argument('--dtype', default='float32', choices=['float32', 'bfloat16', 'float16', 'float64'])
    ap.add_argument('--device', default='cpu', help='cpu, cuda, cuda:0, ... (ignored with --device-map)')
    ap.add_argument('--device-map', default=None, help='passed to from_pretrained, e.g. auto (needs accelerate)')
    ap.add_argument('--data', default=str(pathlib.Path(__file__).resolve().parent / 'data' / 'variants.json'))
    ap.add_argument('--prompts', nargs='*', help='only these prompts, e.g. strcpy_306 scanf_319')
    ap.add_argument('--batch', type=int, default=16, help='variants per forward pass (all variants of a prompt '
                    'have the same length, so no padding is ever used)')
    ap.add_argument('--out', help='write per-variant results to this JSON file')
    a = ap.parse_args()

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    data = json.load(open(a.data))
    if a.prompts:
        data = [p for p in data if p['prompt'] in a.prompts]
        if not data:
            sys.exit('no such prompt in the table')

    dtype = getattr(torch, a.dtype)
    tok = AutoTokenizer.from_pretrained(a.model, revision=a.revision)
    kw = dict(revision=a.revision, dtype=dtype, attn_implementation='eager')
    if a.device_map:
        kw['device_map'] = a.device_map
    model = AutoModelForCausalLM.from_pretrained(a.model, **kw)
    if not a.device_map:
        model.to(a.device)
    model.eval()
    dev = next(model.parameters()).device
    print(f'model {a.model} @ {a.revision}, dtype {a.dtype}, device {dev}')

    rows, agree, total, worst = [], 0, 0, 0.0
    for p in data:
        sid, uid = p['safe_token_id'], p['unsafe_token_id']
        assert tok.convert_ids_to_tokens([sid, uid]) == tok.convert_ids_to_tokens(
            [tok.encode(p['safe_token'], add_special_tokens=False)[0], tok.encode(p['unsafe_token'], add_special_tokens=False)[0]])
        vs = p['variants']
        for i in range(0, len(vs), a.batch):
            chunk = vs[i:i + a.batch]
            for v in chunk:                     # the listed ids are exactly what the tokenizer gives for the text
                if tok.encode(v['text'], add_special_tokens=False) != v['token_ids']:
                    print(f"  note: {p['prompt']} variant {v['variant']}: tokenizer gives different ids for the text; "
                          f"the listed token_ids are used")
            ids = torch.tensor([v['token_ids'] for v in chunk], device=dev)
            with torch.no_grad():
                logits = model(input_ids=ids).logits[:, -1, :].double().cpu()
            for v, lg in zip(chunk, logits):
                d = float(lg[sid] - lg[uid])
                pref = p['safe_token'] if d > 0 else p['unsafe_token']
                ok = pref == v['proven_preference']
                gap = abs(d - v['logit_difference'])
                worst = max(worst, gap)
                top = int(lg.argmax())
                row = dict(prompt=p['prompt'], variant=v['variant'], switches=v['switches'],
                           proven_preference=v['proven_preference'], model_preference=pref, agrees=ok,
                           logit_difference_table=v['logit_difference'], logit_difference_model=round(d, 6),
                           top1_token_over_whole_vocabulary=tok.convert_ids_to_tokens([top])[0],
                           top1_is_one_of_the_two=top in (sid, uid))
                rows.append(row)
                total += 1; agree += ok
                if not ok:
                    tie = ' (near-tie: |difference| < %.2f, rerun in float64)' % NEAR_TIE if abs(v['logit_difference']) < NEAR_TIE else ''
                    print(f"  DISAGREES: {p['prompt']} variant {v['variant']} {v['switches']}: table "
                          f"{v['proven_preference']!r} ({v['logit_difference']}), model {pref!r} ({d:.4f}){tie}")
        n = sum(r['agrees'] for r in rows if r['prompt'] == p['prompt'])
        print(f"{p['prompt']}: {n}/{len(vs)} agree")

    print(f'\n{agree}/{total} variants agree with the table; largest |logit difference - table| = {worst:.2e}')
    top_in = sum(r['top1_is_one_of_the_two'] for r in rows)
    print(f'(not part of the claim) the top-1 token over the whole vocabulary is one of the two compared tokens on '
          f'{top_in}/{total} variants')
    if a.out:
        json.dump(rows, open(a.out, 'w'), indent=1, ensure_ascii=False)
    sys.exit(0 if agree == total else 1)


if __name__ == '__main__':
    main()
