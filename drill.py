"""直播演练：经本地发布与接收接口回放合成来件并查看台账。

默认回放 data/observations.jsonl，可反复执行；每次演练从 /reset 开始，
来件逐条走 /ingest，终端从 /terminals/{id}/feed 续读，最后打印场馆
主管视角和译制席视角。
"""
import argparse
import json
import threading
from pathlib import Path
from urllib.request import Request, urlopen

from service import serve

KIND_NAMES = {
    "official": "正式消息",
    "caption": "普通字幕",
    "fallback": "原文回退",
    "withdrawn": "已撤回",
}
PAST_SLOT = {"none": "无过去时段", "fixed": "过去时段不可替换",
             "replaceable": "过去时段可补发"}


def post(root, path, payload):
    request = Request(root + path, method="POST",
                      data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def get(root, path):
    with urlopen(root + path, timeout=5) as response:
        return json.load(response)


def describe(event):
    kind = KIND_NAMES.get(event["kind"], event["kind"])
    if event["kind"] == "caption":
        return f"[{kind}] 计划于 {event['play_at']} 《{event['text']}》"
    if event["kind"] == "withdrawn":
        return (f"[{kind}] {event['notice']} 第{event['revision']}版 "
                f"原因={event['reason']} 已送达={'是' if event['received'] else '否'} "
                f"{PAST_SLOT[event['past_slot']]}")
    target = event["language"]
    if event["kind"] == "fallback":
        target = f"{event['for_language']}→zh 回退"
    ack = " 需观众确认" if event.get("requires_ack") else ""
    return (f"[{kind}] {event['notice']} 第{event['revision']}版 {target} "
            f"《{event['text']}》 时段{event['window']}{ack}")


def main():
    parser = argparse.ArgumentParser(description="本地直播演练")
    parser.add_argument("--data", default="data/observations.jsonl",
                        help="合成来件（JSONL）")
    parser.add_argument("--message", default="start-message",
                        help="演练结束后查看的通知编号")
    parser.add_argument("--desk", default="ling-63",
                        help="演练结束后查看的译制身份")
    args = parser.parse_args()
    records = [json.loads(line) for line in
               Path(args.data).read_text(encoding="utf-8").splitlines()
               if line.strip()]
    with serve("127.0.0.1", 0) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            root = f"http://127.0.0.1:{server.server_address[1]}"
            post(root, "/reset", {})
            print(f"演练开始，共 {len(records)} 份来件")
            for record in records:
                effect = post(root, "/ingest", record)
                verdict = "受理" if effect.get("accepted") else "拒收"
                reasons = "；".join(effect.get("reasons", []))
                suffix = f"（{reasons}）" if reasons else ""
                print(f"  t={record['observed']:<4} {record['record_id']:<20} "
                      f"{verdict}{suffix}")
            for terminal in get(root, "/terminals"):
                feed = get(root, f"/terminals/{terminal}/feed")
                print(f"\n终端 {terminal} 续读到 {feed['next']} 条事件：")
                for event in feed["events"]:
                    print(f"  #{event['seq']} {describe(event)}")
            print(f"\n场馆主管视角（{args.message}）：")
            print(json.dumps(get(root, f"/messages/{args.message}"),
                             ensure_ascii=False, indent=2))
            print(f"\n译制席视角（{args.desk}）：")
            print(json.dumps(get(root, f"/desks/{args.desk}"),
                             ensure_ascii=False, indent=2))
        finally:
            server.shutdown()
            worker.join(timeout=2)


if __name__ == "__main__":
    main()
