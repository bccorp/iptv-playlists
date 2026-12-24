#!/usr/bin/env python3
"""校验 EPG 映射表：同一频道不能被映射到别的台的 id。

为什么需要：epg_id_map.json 里曾有一条 `"cctv5": "CCTV5+"`，于是清单里所有 CCTV-5
都带上了 CCTV-5+（体育赛事）的 tvg-id，播放器按 tvg-id 拉台标/节目单时，
CCTV-5 那一栏显示的就是 CCTV-5+ 的内容——看起来就是「名称与内容错位」。
这类错误不会导致构建失败，只能靠断言挡。

判定：
  * CCTV 台号或变体（5+ / 4K / 8K）不一致  -> 错误，退出码 1
  * 卫视省份不一致                          -> 警告
"""
import json
import os
import re
import sys

WORK = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, WORK)
from channel_id import cctv_sig  # noqa: E402

PROVINCES = ["北京", "天津", "上海", "重庆", "河北", "山西", "内蒙古", "辽宁", "吉林",
             "黑龙江", "江苏", "浙江", "安徽", "福建", "东南", "江西", "山东", "河南",
             "湖北", "湖南", "广东", "广西", "海南", "四川", "贵州", "云南", "西藏",
             "陕西", "甘肃", "青海", "宁夏", "新疆", "深圳", "兵团", "延边", "三沙",
             "南方", "大湾区", "康巴", "安多", "厦门", "海峡", "泰山"]
# 键和值本来就允许「一个台多种写法」的白名单（键 -> 值的合法差异说明）
ALLOW = {
    "cctv5体育赛事": "键是 CCTV-5+ 的中文名，指向 CCTV5+ 的赛事id，属正常",
}


def main():
    path = os.path.join(WORK, "epg_id_map.json")
    maps = json.load(open(path, encoding="utf-8"))
    errors, warns = [], []
    for region, table in maps.items():
        if not isinstance(table, dict):
            continue
        for key, val in table.items():
            if not val or not str(val).strip():
                continue
            a, b = cctv_sig(key, strict_variant=True), cctv_sig(val, strict_variant=True)
            if a and b and a != b:
                if key in ALLOW:
                    continue
                errors.append(f"[{region}] {key} -> {val}：CCTV 台/版本不一致 {a} vs {b}")
            if "卫视" in key and "卫视" in str(val):
                pk = [p for p in PROVINCES if p in key]
                pv = [p for p in PROVINCES if p in str(val)]
                if pk and pv and pk[0] != pv[0]:
                    warns.append(f"[{region}] {key} -> {val}：省份 {pk[0]} -> {pv[0]}")

    for w in warns[:20]:
        print(f"WARN  {w}")
    for e in errors:
        print(f"ERROR {e}")
    if not errors:
        print(f"[epg-map] ok：{sum(len(t) for t in maps.values() if isinstance(t, dict))} 条映射，"
              f"{len(warns)} 条警告")
        return 0
    print(f"[epg-map] {len(errors)} 条错误：同一个台被映射到了别的台的 EPG id", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())