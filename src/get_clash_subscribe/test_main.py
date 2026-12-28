"""Assert-based checks for main.py.

Run: uv run python src/get_clash_subscribe/test_main.py
"""

import os
import shutil
import tempfile
from datetime import datetime, timedelta

import yaml

import main


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code

    def close(self):
        pass


def test_dedupe_proxies():
    proxies = [
        {"name": "a", "server": "1.1.1.1", "port": 443},
        {"name": "b", "server": "1.1.1.1", "port": 8443},  # same server, new port
        {"name": "a2", "server": "1.1.1.1", "port": 443},  # same server:port
        {"name": "a", "server": "2.2.2.2", "port": 443},  # duplicate name
    ]
    assert [p["name"] for p in main.dedupe_proxies(proxies)] == ["a", "b"]


def test_is_local_server():
    assert main.is_local_server("192.168.1.1")
    assert main.is_local_server("localhost")
    assert main.is_local_server("")
    assert not main.is_local_server("example.com")
    assert not main.is_local_server("8.8.8.8")


def test_reality_short_id():
    assert main.has_valid_reality_short_id({"type": "ss"})
    assert main.has_valid_reality_short_id({"reality-opts": {"short-id": "ab12"}})
    assert not main.has_valid_reality_short_id({"reality-opts": {"short-id": ""}})
    assert not main.has_valid_reality_short_id({"reality-opts": {"short-id": "zz"}})


def test_process_proxies_handles_bad_input():
    assert main.process_proxies("proxies:\n") == []
    assert main.process_proxies("") == []
    assert main.process_proxies("- just a list") == []
    assert main.process_proxies("proxies: {not: a list}") == []


def test_process_proxies_filters_and_prefixes():
    content = yaml.safe_dump(
        {
            "proxies": [
                {"name": "ok", "server": "example.com", "port": 443, "type": "ss"},
                {"name": "local", "server": "192.168.1.2", "port": 443, "type": "ss"},
                {"name": "web", "server": "example.org", "port": 80, "type": "http"},
                {
                    "name": "bad\x01name",
                    "server": "example.net",
                    "port": 443,
                    "type": "ss",
                },
                {"name": "TG promo", "server": "example.io", "port": 443, "type": "ss"},
                {
                    "name": "reality",
                    "server": "example.edu",
                    "port": 443,
                    "type": "vless",
                    "reality-opts": {"short-id": ""},
                },
            ]
        }
    )
    kept = main.process_proxies(content)
    assert [p["name"] for p in kept] == ["X_ok", "X_badname"], kept
    assert all(p["cipher"] == "auto" for p in kept)


def test_fetch_and_process_keeps_url_order():
    urls = ["u1", "u2", "u3"]
    contents = {
        "u1": yaml.safe_dump(
            {"proxies": [{"name": "one", "server": "a.com", "port": 1}]}
        ),
        "u2": None,
        "u3": yaml.safe_dump(
            {"proxies": [{"name": "three", "server": "c.com", "port": 3}]}
        ),
    }
    orig_fetch = main.fetch_content
    try:
        main.fetch_content = lambda url: contents[url]
        kept = main.fetch_and_process_subscriptions(urls)
    finally:
        main.fetch_content = orig_fetch
    assert [p["name"] for p in kept] == ["X_one", "X_three"]


def test_probe_date_walks_back():
    today = datetime.now().date()
    orig_get = main.requests.get
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        date = datetime.strptime(os.path.basename(url)[:8], "%Y%m%d").date()
        # The first template only publishes yesterday; the second publishes everything.
        missing_today = date == today and "v2rayshare" in url
        return FakeResponse(404 if missing_today else 200)

    try:
        main.requests.get = fake_get
        assert main.probe_date() == today - timedelta(days=1)
    finally:
        main.requests.get = orig_get
    assert calls, "probe_date should probe the sources"

    def all_ok(url, **kwargs):
        return FakeResponse(200)

    try:
        main.requests.get = all_ok
        assert main.probe_date() == today
    finally:
        main.requests.get = orig_get

    def all_missing(url, **kwargs):
        return FakeResponse(404)

    try:
        main.requests.get = all_missing
        assert main.probe_date() == today - timedelta(days=main.PROBE_DAYS - 1)
    finally:
        main.requests.get = orig_get


def test_convert_list_to_yaml():
    expected = {"payload": ["DOMAIN,a.com", "DOMAIN,b.com"]}
    assert (
        yaml.safe_load(
            main.convert_list_to_yaml("DOMAIN,a.com\n# comment\n\nDOMAIN,b.com")
        )
        == expected
    )
    assert (
        yaml.safe_load(main.convert_list_to_yaml("- DOMAIN,a.com\n- DOMAIN,b.com"))
        == expected
    )
    assert (
        yaml.safe_load(
            main.convert_list_to_yaml("payload:\n  - DOMAIN,a.com\n  - DOMAIN,b.com\n")
        )
        == expected
    )


def test_strip_group_name_prefix_remaps_all_references():
    cfg = {
        "proxy-groups": [
            {
                "name": "ermao.net | ♻️ 自动选择",
                "type": "url-test",
                "proxies": ["ermao.net | 节点", "DIRECT"],
            },
            {"name": "ermao.net | 节点", "type": "select", "proxies": []},
            {"name": "DIRECT", "type": "select"},
        ],
        "rules": [
            "DOMAIN,a.com,ermao.net | 节点,no-resolve",
            "MATCH,ermao.net | ♻️ 自动选择",
        ],
        "sub-rules": {"sub1": ["DOMAIN,b.com,ermao.net | 节点"]},
    }
    main.strip_group_name_prefix(cfg, "ermao.net | ")
    assert [g["name"] for g in cfg["proxy-groups"]] == ["♻️ 自动选择", "节点", "DIRECT"]
    assert cfg["proxy-groups"][0]["proxies"] == ["节点", "DIRECT"]
    assert "proxies" not in cfg["proxy-groups"][2]
    assert cfg["rules"] == ["DOMAIN,a.com,节点,no-resolve", "MATCH,♻️ 自动选择"]
    assert cfg["sub-rules"]["sub1"] == ["DOMAIN,b.com,节点"]


def test_merge_dedupes_across_batches():
    cfg = {
        "proxies": [
            {"name": "orig", "server": "1.1.1.1", "port": 443},
            {"name": "orig-dup", "server": "1.1.1.1", "port": 443},
        ],
        "proxy-groups": [
            {"name": "ermao.net | ♻️ 自动选择", "type": "url-test", "proxies": ["orig"]}
        ],
    }
    lb = [
        {"name": "lb1", "server": "2.2.2.2", "port": 443},
        {"name": "orig", "server": "3.3.3.3", "port": 443},
    ]
    auto = [
        {"name": "lb1", "server": "4.4.4.4", "port": 443},
        {"name": "auto1", "server": "5.5.5.5", "port": 443},
    ]
    out = main.merge_proxies_to_config(cfg, lb, auto)
    # Same server:port under a different name is legal, so only name collisions drop.
    assert [p["name"] for p in out["proxies"]] == ["orig", "orig-dup", "lb1", "auto1"]
    group = next(g for g in out["proxy-groups"] if g["name"].endswith("♻️ 自动选择"))
    assert group["proxies"] == ["🪐 负载均衡", "orig", "auto1"]


def test_prune_group_references():
    cfg = {
        "proxies": [{"name": "kept", "server": "1.1.1.1", "port": 443}],
        "proxy-groups": [
            {
                "name": "G",
                "type": "select",
                "proxies": ["kept", "missing", "DIRECT", "G"],
            },
            {"name": "H", "type": "select"},
        ],
    }
    main.prune_group_references(cfg)
    assert cfg["proxy-groups"][0]["proxies"] == ["kept", "DIRECT", "G"]
    assert "proxies" not in cfg["proxy-groups"][1]


def test_resolve_path_is_repo_relative():
    root = os.path.dirname(os.path.dirname(main.BASE_DIR))
    assert main.resolve_path("./public/rules") == os.path.join(root, "public", "rules")
    absolute = os.path.abspath("x")
    assert main.resolve_path(absolute) == absolute


def test_apply_rule_config_overrides_upstream():
    cfg = {"rule-providers": {"old": {"url": "x"}}, "rules": ["MATCH,DIRECT"]}
    out = main.apply_rule_config(cfg)
    providers = out["rule-providers"]
    assert set(providers) == set(main.CONFIG["rule_providers"])
    assert providers["reject"]["behavior"] == "domain"
    assert providers["applications"]["behavior"] == "classical"
    assert providers["telegramcidr"]["behavior"] == "ipcidr"
    assert providers["reject"]["path"] == "./rules/reject.yaml"
    assert out["rules"] == list(main.CONFIG["rules"])
    assert out["rules"][-1] == "MATCH,🐟 漏网之鱼"


def test_apply_rule_config_keeps_upstream_when_unset():
    orig = main.CONFIG["rule_providers"]
    try:
        main.CONFIG["rule_providers"] = {}
        cfg = {"rule-providers": {"old": {"url": "x"}}, "rules": ["MATCH,DIRECT"]}
        out = main.apply_rule_config(cfg)
        assert out["rule-providers"] == {"old": {"url": "x"}}
        assert out["rules"] == ["MATCH,DIRECT"]
    finally:
        main.CONFIG["rule_providers"] = orig


def test_download_rule_providers_prunes_stale_files():
    tmp = tempfile.mkdtemp()
    orig_fetch, orig_dir = main.fetch_content, main.CONFIG["rules_dir"]
    try:
        stale = os.path.join(tmp, "old.yaml")
        with open(stale, "w", encoding="utf-8") as f:
            f.write("payload: []")
        main.CONFIG["rules_dir"] = tmp
        main.fetch_content = lambda url: "DOMAIN,a.com"

        cfg = {"rule-providers": {"new": {"url": "https://example.com/new.list"}}}
        main.download_rule_providers(cfg)

        assert not os.path.exists(stale)
        with open(os.path.join(tmp, "new.yaml"), encoding="utf-8") as f:
            assert yaml.safe_load(f) == {"payload": ["DOMAIN,a.com"]}
        assert cfg["rule-providers"]["new"]["path"] == "./rules/new.yaml"
        assert cfg["rule-providers"]["new"]["url"].endswith("/new.yaml")
    finally:
        main.CONFIG["rules_dir"] = orig_dir
        main.fetch_content = orig_fetch
        shutil.rmtree(tmp)


def test_download_rule_providers_normalizes_filename_case():
    tmp = tempfile.mkdtemp()
    orig_fetch, orig_dir = main.fetch_content, main.CONFIG["rules_dir"]
    try:
        with open(os.path.join(tmp, "Apple.yaml"), "w", encoding="utf-8") as f:
            f.write("payload: []")
        main.CONFIG["rules_dir"] = tmp
        main.fetch_content = lambda url: "DOMAIN,a.com"

        cfg = {"rule-providers": {"apple": {"url": "https://example.com/apple.list"}}}
        main.download_rule_providers(cfg)

        assert os.listdir(tmp) == ["apple.yaml"]
        with open(os.path.join(tmp, "apple.yaml"), encoding="utf-8") as f:
            assert yaml.safe_load(f) == {"payload": ["DOMAIN,a.com"]}
    finally:
        main.CONFIG["rules_dir"] = orig_dir
        main.fetch_content = orig_fetch
        shutil.rmtree(tmp)


def test_download_rule_providers_cleans_up_when_none_configured():
    tmp = tempfile.mkdtemp()
    orig_dir = main.CONFIG["rules_dir"]
    try:
        stale = os.path.join(tmp, "Apple.yaml")
        with open(stale, "w", encoding="utf-8"):
            pass
        main.CONFIG["rules_dir"] = tmp
        main.download_rule_providers({"rule-providers": {}})
        assert not os.path.exists(stale)

        missing = os.path.join(tmp, "nope")
        main.CONFIG["rules_dir"] = missing
        main.download_rule_providers({})
        assert not os.path.exists(missing)
    finally:
        main.CONFIG["rules_dir"] = orig_dir
        shutil.rmtree(tmp)


def test_write_config_is_atomic():
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "clash.yml")
        main.write_config({"proxies": [{"name": "a"}]}, path)
        assert not os.path.exists(path + ".tmp")
        with open(path, encoding="utf-8") as f:
            assert yaml.safe_load(f) == {"proxies": [{"name": "a"}]}

        missing = os.path.join(tmp, "missing", "clash.yml")
        try:
            main.write_config({"a": 1}, missing)
        except OSError:
            pass
        else:
            raise AssertionError("write_config should raise on unwritable path")
        assert not os.path.exists(missing + ".tmp")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")
