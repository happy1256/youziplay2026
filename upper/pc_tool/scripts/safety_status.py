#!/usr/bin/env python3
"""Read the optional module status; does not start cameras, models or audio."""
import argparse,json,pathlib,time
ROOT=pathlib.Path(__file__).resolve().parents[1]

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=pathlib.Path,default=ROOT);parser.add_argument('--watch',action='store_true')
    args=parser.parse_args();path=args.root/'logs/safety-controller.json'
    while True:
        try:
            data=json.loads(path.read_text(encoding='utf-8'))
            print(json.dumps(data,ensure_ascii=False,indent=2),flush=True)
        except (OSError,ValueError):print('Safety status not yet available',flush=True)
        if not args.watch:return
        time.sleep(2)

if __name__=='__main__':main()
