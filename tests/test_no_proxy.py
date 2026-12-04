"""本项目一律直连,不使用任何代理(2026-12-04 决定,原因见 config.py 开头)。

Docker 会把宿主机配的 HTTP_PROXY 注入容器,微信 TCP 流量又被 Docker Desktop 透明转给代理,
实测出口变成异国 IP、发图上传反复失败、新号被风控。这些测试防止以后又把代理带回来。
"""
import os
import re
import socket
import subprocess
import sys
import threading
import unittest
import unittest.mock
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def reaches_proxy(make_opener):
    """起一个假代理并把环境变量指向它,看 make_opener() 造出的 opener 会不会把请求发给它。
    注意必须在设好环境变量【之后】才构造 opener:urllib 的 ProxyHandler 是构造时读环境变量的。"""
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); srv.settimeout(3)
    got = []

    def accept():
        try:
            c, _ = srv.accept(); got.append(c.recv(200)); c.close()
        except Exception:
            pass
    t = threading.Thread(target=accept, daemon=True); t.start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    with unittest.mock.patch.dict(os.environ, {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url}):
        try:
            make_opener().open("http://example.invalid/", timeout=2)
        except Exception:
            pass
    t.join(4); srv.close()
    return bool(got)


class Direct(unittest.TestCase):
    def test_config_strips_proxy_env_on_import(self):
        env = dict(os.environ, **{k: "http://10.9.9.9:7890" for k in PROXY_ENV})
        out = subprocess.run(
            [sys.executable, "-c",
             "import config, os; print([k for k in %r if os.environ.get(k)], os.environ.get('no_proxy'))" % (PROXY_ENV,)],
            cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "[] *")

    def test_llm_opener_never_uses_a_proxy(self):
        from core import llm
        for arg in (None, "", "http://127.0.0.1:1"):
            self.assertFalse(reaches_proxy(lambda: llm._opener(arg)), f"_opener({arg!r}) 把请求发给了代理")

    def test_tools_opener_never_uses_a_proxy(self):
        from core import tools
        self.assertFalse(reaches_proxy(lambda: tools._proxy_opener()))

    def test_search_proxy_only_when_configured_and_valid(self):
        from core import tools, shared_config
        for val, want in (("http://1.2.3.4:7890", "http://1.2.3.4:7890"), ("", ""), ("junk", ""), ("ftp://x", "")):
            with unittest.mock.patch.object(shared_config, "load", return_value={"search_proxy": val}):
                self.assertEqual(tools.search_proxy(), want)
        with unittest.mock.patch.object(shared_config, "load", return_value={}):
            self.assertEqual(tools.search_proxy(), "")

    def test_control_the_check_itself_detects_a_proxy(self):
        # 对照:一个没经过 config 的普通 build_opener() 会读环境变量,这个检查必须能发现它(否则上面几条是空转)。
        # config 会把 no_proxy 设成 *,所以这里临时去掉 no_proxy 再测。
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("no_proxy", None); os.environ.pop("NO_PROXY", None)
            self.assertTrue(reaches_proxy(urllib.request.build_opener))

    def test_proxy_is_not_an_accepted_llm_setting(self):
        src = open(os.path.join(ROOT, "core", "llm.py"), encoding="utf-8").read()
        self.assertIn('for k in ("provider", "vision_provider", "max_tokens", "temperature"):', src)
        self.assertNotIn('"vision_provider", "proxy"', src)

    def test_source_never_builds_a_real_proxy_handler_or_forwards_proxy_env(self):
        bad = []
        files = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split()
        for f in files:
            if f.startswith("tests/") or f == "core/tools.py":  # tools.py:仅 web_search 的可选搜索代理
                continue
            src = open(os.path.join(ROOT, f), encoding="utf-8").read()
            if re.search(r"ProxyHandler\(\s*\{\s*[\"']https?[\"']", src):
                bad.append(f + ": 构造了带地址的 ProxyHandler")
            if re.search(r"env\[k\]\s*=\s*os\.environ\[k\]", src) and "proxy" in src.lower():
                bad.append(f + ": 把环境变量里的代理透传给了容器")
        self.assertEqual(bad, [])

    def test_start_scripts_and_wechat_wrapper_unset_proxy(self):
        for f in ("docker/start.sh", "docker/ubuntu-manual/start-ubuntu-wechat"):
            self.assertIn("unset http_proxy", open(os.path.join(ROOT, f), encoding="utf-8").read(), f)
        for f in ("docker/Dockerfile", "docker/ubuntu-manual/Dockerfile"):
            self.assertIn("unset http_proxy https_proxy", open(os.path.join(ROOT, f), encoding="utf-8").read(), f)


if __name__ == "__main__":
    unittest.main()
