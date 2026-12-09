#!/usr/bin/env python3
"""从 core/direct_send_profiles.py 生成 wxdirect_offsets.h(C 版直发 .so 的唯一偏移来源)。

用法: python3 gen_offsets.py <sha256> > wxdirect_offsets.h
只支持 req.style == "maker" 且 revoke.style == "batch" 的版本(4.1.13 这类),
这是 LD_PRELOAD 原生直发 .so 目前覆盖的范围。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from core.direct_send_profiles import PROFILES  # noqa: E402


def main():
    sha = sys.argv[1]
    p = PROFILES.get(sha)
    if not p:
        sys.exit(f"没有这个版本的 profile: {sha}")
    if p["req"].get("style") != "maker" or (p.get("revoke") or {}).get("style") != "batch":
        sys.exit("原生 .so 只支持 maker + batch 版本(如 4.1.13)")
    f, rv, q, r = p["fields"], p["revoke"], p["quote"], p["revoke"]["row"]
    vinfo = p["req"]["voice"]["info"]
    out = [f'/* 自动生成,勿手改。源: core/direct_send_profiles.py ({p["name"]}) */',
           "#ifndef WXDIRECT_OFFSETS_H", "#define WXDIRECT_OFFSETS_H", ""]
    out.append(f'#define WX_SHA "{sha}"')
    out.append(f'#define WX_PROFILE "{p["name"]}"')

    def d(name, v):
        out.append(f"#define {name} 0x{v:x}UL")

    # 函数(模块内偏移)
    for k in ("sendMessage", "svcA", "svcB", "svcC", "opNew", "strAssign", "coLaunch"):
        d("OFF_" + k.upper(), p[k])
    d("OFF_SVCVT", p["svcVt"])
    d("OFF_APPCTX", p["appCtx"])
    d("OFF_TYPEINFO", p["typeInfo"])
    d("EXEC_OFF", p["execOff"])
    # 请求创建函数(maker)
    for k in ("text", "image", "video", "file"):
        d("MK_" + k.upper(), p["req"][k]["maker"])
    d("MK_VOICE", p["req"]["voice"]["maker"])
    out.append(f"#define VOICE_FMT {vinfo[0]}")
    out.append(f"#define VOICE_A {vinfo[1]}")
    out.append(f"#define VOICE_B {vinfo[2]}")
    # 字段偏移
    for k in ("one", "seven", "to", "type", "sub", "len", "content", "path", "filename",
              "voiceData", "atList", "objSize"):
        d("FLD_" + k.upper(), f[k])
    vf = f["video_flags"][0]
    d("VIDEO_FLAG_OFF", vf[0])
    out.append(f"#define VIDEO_FLAG_VAL {vf[1]}")
    # 撤回(batch)
    d("RV_SVC", rv["revokeSvc"])
    d("RV_SVCVT", rv["revokeSvcVt"])
    d("RV_BATCH", rv["batch"])
    d("RV_MBL", rv["msgByLocalId"])
    d("RV_MSGFOUND", rv["msgFound"])
    d("RV_TOROW", rv["toRow"])
    d("RV_ROWSIZE", rv["rowSize"])
    d("ROW_TIME", r["time"])
    d("ROW_LOCALID", r["localId"])
    d("ROW_SORTSEQ", r["sortSeq"])
    d("ROW_DISPNAME", r["displayName"])
    # 置顶(没有该项的 profile 不生成,.so 里自动关掉置顶)
    if p.get("pin"):
        out.append("#define HAVE_PIN 1")
        d("PIN_SVC", p["pin"]["svc"])
        d("PIN_SETTOP", p["pin"]["setTop"])
    # 合并转发(没有该项的 profile 不生成)
    if p.get("fwd"):
        out.append("#define HAVE_FWD 1")
        d("FWD_CTOR", p["fwd"]["ctor"])
        d("FWD_LIST", p["fwd"]["list"])
        d("FWD_ROWS", p["fwd"]["rows"])
        d("FWD_REQSIZE", p["fwd"]["reqSize"])
    # 视频下载(没有该项的 profile 不生成)
    if p.get("dlvideo"):
        dl = p["dlvideo"]
        out.append("#define HAVE_DL 1")
        d("DL_START", dl["start"])
        d("DL_SIZE", dl["size"])
        d("DL_SIZEOFF", dl["sizeOff"])
        out.append("#define DL_WORDS { " + ", ".join(f"{{0x{o:x}UL, 0x{v:x}ULL}}" for o, v in sorted(dl["words"].items())) + " }")
        out.append(f"#define DL_NWORDS {len(dl['words'])}")
    # 引用
    d("Q_ROWOFF", q["rowOff"])
    d("Q_ROWSET", q["rowSet"])
    d("Q_CHAT", q["chat"])
    d("Q_TIME", q["time"])
    d("Q_LOCALID", q["localId"])
    d("Q_SORTSEQ", q["sortSeq"])
    d("Q_FLAG", q["flag"])
    d("Q_MD5", q["md5"])
    d("Q_ROWCOPY", q["rowCopy"])
    out.append(f"#define Q_TYPE {q['type']}")
    out.append(f"#define Q_SUB {q['sub']}")
    out.append("")
    out.append("#endif")
    print("\n".join(out))


if __name__ == "__main__":
    main()
