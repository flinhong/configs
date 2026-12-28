import os
import sys
import time
import logging
import ipaddress
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

import requests
import yaml

# Disable SSL warnings
requests.packages.urllib3.disable_warnings()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Config paths (public/...) are repo-relative, i.e. two levels above this script.
PROJECT_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))

# Load configuration
CONFIG_PATH = os.path.join(BASE_DIR, "sources.yaml")
with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG = yaml.safe_load(f)

# How many days back probe_date() is willing to search for a published file.
PROBE_DAYS = 3


def resolve_path(path):
    """Resolve config paths against the repo root, not the CWD or script dir."""
    if os.path.isabs(path):
        return path
    return os.path.normpath(os.path.join(PROJECT_ROOT, path))


def setup_logging():
    log_dir = resolve_path(CONFIG["log_dir"])
    os.makedirs(log_dir, exist_ok=True)

    log_file = os.path.join(
        log_dir, f"{time.strftime('%Y-%m', time.localtime())}-update.log"
    )
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


def is_local_server(server_address):
    """Check if the server address is a local IP or localhost."""
    if not server_address:
        return True  # Treat empty as invalid/local to skip

    s = str(server_address).lower()
    if s == "localhost":
        return True

    try:
        ip = ipaddress.ip_address(s)
        # Check for private (10., 192.168., 172.16.), loopback (127.), or link-local
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return True
        # Specific check for 0.0.0.0 (though is_private/reserved usually catches it)
        if str(ip) == "0.0.0.0":
            return True
    except ValueError:
        # Not an IP address, likely a domain name.
        # We assume domains are public unless it's 'localhost' (checked above).
        pass

    return False


def has_valid_reality_short_id(proxy):
    """Return True if the proxy has no reality-opts, or a valid hex short-id."""
    if "reality-opts" not in proxy:
        return True
    reality_opts = proxy.get("reality-opts", {})
    raw_short_id = str(reality_opts.get("short-id", "")).strip()
    if not raw_short_id:
        return False
    return all(c in "0123456789abcdefABCDEF" for c in raw_short_id)


def dedupe_proxies(proxies, seen_servers=None, seen_names=None):
    """Return a new list without duplicate server:port or duplicate name entries.

    `seen_servers`/`seen_names` let callers seed the sets (e.g. from the original
    proxies) so cross-batch duplicates are also dropped; they are updated in place.
    """
    if seen_servers is None:
        seen_servers = set()
    if seen_names is None:
        seen_names = set()
    unique = []
    for p in proxies:
        server = str(p.get("server", "")).lower()
        port = str(p.get("port", ""))
        name = str(p.get("name", "")).strip()
        if not server or not name:
            continue
        if (server, port) in seen_servers or name in seen_names:
            continue
        seen_servers.add((server, port))
        seen_names.add(name)
        unique.append(p)
    return unique


def url_available(url):
    """Check a URL without downloading the body.

    Uses a streamed GET because some CDNs reject or mishandle HEAD requests.
    """
    try:
        response = requests.get(
            url, headers=CONFIG["headers"], timeout=10, verify=False, stream=True
        )
        try:
            return response.status_code in CONFIG["success_status_codes"]
        finally:
            response.close()
    except Exception as e:
        logging.info(f"Error probing {url}: {e}")
        return False


def probe_date():
    """Return the newest date for which ALL date-based sources are published.

    Walks back up to PROBE_DAYS days so a slow source doesn't pin us to an
    unverified fallback."""
    today = datetime.now().date()
    date_templates = CONFIG["date_based_url_templates"]
    if not date_templates:
        return today

    for offset in range(PROBE_DAYS):
        candidate = today - timedelta(days=offset)
        if all(
            url_available(
                entry["url"].format(date=candidate.strftime(entry["date_format"]))
            )
            for entry in date_templates
        ):
            logging.info(f"All date-based sources available for {candidate}, using it")
            return candidate
        logging.info(f"Date-based sources incomplete for {candidate}")

    oldest = today - timedelta(days=PROBE_DAYS - 1)
    logging.warning(
        f"No complete date found in the last {PROBE_DAYS} days, falling back to {oldest}"
    )
    return oldest


def fetch_content(url):
    """Fetch content from URL with timeout and validation."""
    try:
        logging.info(f"Downloading: {url}")
        response = requests.get(
            url, headers=CONFIG["headers"], timeout=CONFIG["timeout"], verify=False
        )
        if response.status_code in CONFIG["success_status_codes"]:
            return response.content.decode("utf-8", errors="replace")
        else:
            logging.warning(
                f"Failed to fetch {url}, status code: {response.status_code}"
            )
            return None
    except Exception as e:
        logging.warning(f"Exception fetching {url}: {e}")
        return None


def parse_yaml_safe(content):
    """Safely parse YAML content."""
    try:
        return yaml.safe_load(content)
    except yaml.YAMLError as e:
        logging.warning(f"YAML parsing error: {e}")
        return None


def process_proxies(content):
    """Extract, filter, and rename proxies from YAML content."""
    data = parse_yaml_safe(content)
    proxies = data.get("proxies") if isinstance(data, dict) else None
    if not isinstance(proxies, list):
        return []

    filter_keywords = CONFIG["filter_keywords"]

    valid_proxies = []
    invalid_reality = []
    for proxy in proxies:
        # 1. Check necessary fields
        if "name" not in proxy or not proxy["name"]:
            continue
        if "server" not in proxy or not proxy["server"]:
            continue

        # 2. Filter Local IPs
        if is_local_server(proxy["server"]):
            continue

        # 3. Filter http type proxies
        if proxy.get("type", "").lower() == "http":
            continue

        # 4. Filter reality-opts with invalid short-id
        if not has_valid_reality_short_id(proxy):
            invalid_reality.append(proxy.get("name", "unknown"))
            continue

        # 4. Fix missing cipher
        if "cipher" not in proxy or not proxy["cipher"]:
            proxy["cipher"] = "auto"

        # 5. Clean name: remove non-printable characters
        clean_name = "".join(
            ch for ch in str(proxy["name"]) if ch.isprintable()
        ).strip()
        if not clean_name:
            continue
        proxy["name"] = clean_name

        # 6. Filter unwanted names
        if any(kw in proxy["name"] for kw in filter_keywords):
            continue

        # 7. Rename to avoid collisions
        proxy["name"] = f"X_{proxy['name']}"
        valid_proxies.append(proxy)

    if invalid_reality:
        logging.warning(
            f"Filtered {len(invalid_reality)} proxies with invalid reality-opts short-id "
            f"(e.g. {', '.join(str(n) for n in invalid_reality[:5])})"
        )
    return valid_proxies


def fetch_and_process_subscriptions(urls):
    """Concurrent fetch and process of multiple subscription URLs.

    Results are collected in `urls` order (not completion order) so the
    generated config is byte-stable across runs."""
    all_proxies = []
    if not urls:
        return all_proxies

    with ThreadPoolExecutor(max_workers=5) as executor:
        for url, content in zip(urls, executor.map(fetch_content, urls)):
            if not content:
                continue
            try:
                all_proxies.extend(process_proxies(content))
            except Exception as e:
                logging.error(f"Error processing {url}: {e}")

    return dedupe_proxies(all_proxies)


def merge_proxies_to_config(config, lb_proxies, auto_proxies):
    """Merge proxies into the main configuration logic."""

    # 1. Filter and Update Proxy List
    original_proxies = config.get("proxies") or []

    # Filter original proxies for reality-opts without short-id
    filtered_original = [p for p in original_proxies if has_valid_reality_short_id(p)]
    dropped = len(original_proxies) - len(filtered_original)
    if dropped:
        logging.warning(
            f"Filtered {dropped} original proxies with invalid reality-opts short-id"
        )
    # Duplicate names break client parsing; duplicate server:port is legal, so
    # only names are checked here (dropping by server:port would also orphan
    # group references).
    seen_names = set()
    original_proxies = []
    for p in filtered_original:
        name = str(p.get("name", "")).strip()
        if name and name not in seen_names:
            seen_names.add(name)
            original_proxies.append(p)
    logging.info(f"Filtered original proxies: {len(original_proxies)} remaining")

    # Cross-batch dedup: drop fetched proxies already present in the original list
    # and collisions between the lb and auto batches, so the final list has no
    # duplicate server:port or name entries (duplicate names break client parsing).
    seen_servers = {
        (str(p.get("server", "")).lower(), str(p.get("port", "")))
        for p in original_proxies
    }
    lb_proxies = dedupe_proxies(lb_proxies, seen_servers, seen_names)
    auto_proxies = dedupe_proxies(auto_proxies, seen_servers, seen_names)
    logging.info(
        f"After cross-batch dedup: {len(lb_proxies)} lb, {len(auto_proxies)} auto proxies"
    )

    # Add both sets of proxies to the main list
    original_proxies.extend(lb_proxies)
    original_proxies.extend(auto_proxies)
    config["proxies"] = original_proxies

    # 2. Update Proxy Groups
    groups = config.get("proxy-groups") or []

    # Logic for Load Balance Group (from lb_proxies)
    if lb_proxies:
        lb_group = {
            "name": "🪐 负载均衡",
            "type": "load-balance",
            "url": "https://client3.google.com/generate_204",
            "interval": 120,
            "strategy": "consistent-hashing",
            "proxies": [p["name"] for p in lb_proxies],
        }
        groups.append(lb_group)

    # Logic for Auto Select Group (modified by both)
    # Match by suffix: the main config names this group "ermao.net | ♻️ 自动选择".
    auto_select_group = next(
        (g for g in groups if str(g.get("name", "")).endswith("♻️ 自动选择")), None
    )

    if auto_select_group:
        current_proxies = auto_select_group.get("proxies") or []

        # Add "🪐 负载均衡" to Auto Select if it exists
        if lb_proxies:
            if "🪐 负载均衡" not in current_proxies:
                current_proxies.insert(0, "🪐 负载均衡")

            auto_select_group["url"] = "https://client3.google.com/generate_204"
            auto_select_group["interval"] = 60
            auto_select_group["tolerance"] = 1

        # Add auto_proxies directly to Auto Select
        if auto_proxies:
            current_proxies.extend([p["name"] for p in auto_proxies])

            auto_select_group["url"] = "https://client3.google.com/generate_204"
            auto_select_group["interval"] = 60
            auto_select_group["tolerance"] = 5

        auto_select_group["proxies"] = current_proxies

    config["proxy-groups"] = groups
    return config


def convert_list_to_yaml(content):
    """Normalize rule-provider content into a Clash `payload:` YAML document.

    Accepts plain text lists, `- item` lines, and content that is already a
    `payload:` document, so re-processing never nests payloads."""
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError:
        data = None

    if isinstance(data, dict):
        data = data.get("payload")
    if isinstance(data, list) and all(isinstance(item, str) for item in data):
        lines = data
    else:
        lines = []
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                stripped = stripped[2:].strip()
            if stripped and not stripped.startswith("#"):
                lines.append(stripped)

    return yaml.dump(
        {"payload": lines},
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )


def apply_rule_config(config):
    """Replace the upstream rule-providers/rules with the ones from
    sources.yaml, so rules no longer depend on what the main subscription ships."""
    providers = CONFIG.get("rule_providers") or {}
    if not providers:
        return config

    config["rule-providers"] = {
        name: {
            "type": "http",
            "behavior": spec.get("behavior", "domain"),
            "url": spec["url"],
            "path": f"./rules/{name}.yaml",
            "interval": spec.get("interval", 86400),
        }
        for name, spec in providers.items()
    }

    rules = CONFIG.get("rules") or []
    if rules:
        config["rules"] = list(rules)

    logging.info(f"Using {len(providers)} rule-providers from sources.yaml")
    return config


def download_rule_providers(config):
    providers = config.get("rule-providers") or {}
    rules_dir = resolve_path(CONFIG["rules_dir"])
    if providers:
        os.makedirs(rules_dir, exist_ok=True)

    for name, provider in providers.items():
        url = provider.get("url", "")
        if not url:
            continue

        local_filename = f"{name}.yaml"
        local_path = os.path.join(rules_dir, local_filename)

        content = fetch_content(url)
        if not content:
            logging.warning(
                f"Failed to download rule-provider {name} from {url}, keeping original URL"
            )
            continue

        try:
            # Drop case-variant leftovers (Apple.yaml vs apple.yaml) so the
            # canonical name is used on case-insensitive filesystems.
            for existing in os.listdir(rules_dir):
                if (
                    existing != local_filename
                    and existing.lower() == local_filename.lower()
                ):
                    os.remove(os.path.join(rules_dir, existing))
            with open(local_path, "w", encoding="utf-8") as f:
                f.write(convert_list_to_yaml(content))
            logging.info(f"Downloaded rule-provider {name} -> {local_path}")
        except Exception as e:
            logging.error(f"Failed to write rule-provider {name}: {e}")
            continue

        provider["url"] = f"{CONFIG['rules_base_url']}/{local_filename}"
        provider["path"] = f"./rules/{local_filename}"
        logging.info(f"Updated rule-provider {name} URL to {provider['url']}")

    # Drop files left over from providers that no longer exist upstream (also
    # covers upstream dropping rule-providers entirely).
    if os.path.isdir(rules_dir):
        keep = {f"{name}.yaml" for name in providers}
        for filename in os.listdir(rules_dir):
            if filename.endswith(".yaml") and filename not in keep:
                os.remove(os.path.join(rules_dir, filename))
                logging.info(f"Removed stale rule-provider file {filename}")


BUILTIN_POLICIES = {"DIRECT", "REJECT", "PASS", "GLOBAL", "REJECT-DROP", "COMPATIBLE"}


def prune_group_references(config):
    """Drop group entries that point at proxies/groups no longer in the config
    (e.g. filtered out above), so Clash never sees a dangling name."""
    proxy_names = {str(p.get("name", "")).strip() for p in config.get("proxies") or []}
    group_names = {g.get("name") for g in config.get("proxy-groups") or []}
    allowed = proxy_names | group_names | BUILTIN_POLICIES

    removed = 0
    for g in config.get("proxy-groups") or []:
        if "proxies" in g:
            refs = g["proxies"] or []
            kept = [p for p in refs if p in allowed]
            removed += len(refs) - len(kept)
            g["proxies"] = kept

    if removed:
        logging.warning(f"Removed {removed} dangling proxy-group references")
    return config


def strip_group_name_prefix(config, prefix):
    """Strip `prefix` from proxy-group names and update all references to them
    in group proxy lists, rules and sub-rules, so nothing is left dangling."""
    groups = config.get("proxy-groups", [])
    renamed = {}
    for g in groups:
        name = g.get("name", "")
        if name.startswith(prefix):
            new_name = name[len(prefix) :]
            if new_name:
                renamed[name] = new_name
                g["name"] = new_name

    if not renamed:
        return config

    def remap(name):
        return renamed.get(name, name)

    # Update group -> group references
    for g in groups:
        if "proxies" in g:
            g["proxies"] = [remap(p) for p in g.get("proxies") or []]

    # Update rules: remap every comma-separated field (the policy name can appear
    # before trailing options like no-resolve, so don't assume it is last).
    def remap_rule(rule):
        return ",".join(remap(part) for part in str(rule).split(","))

    config["rules"] = [remap_rule(rule) for rule in config.get("rules") or []]
    for sub_rules in (config.get("sub-rules") or {}).values():
        if isinstance(sub_rules, list):
            sub_rules[:] = [remap_rule(rule) for rule in sub_rules]

    logging.info(
        f"Renamed {len(renamed)} proxy-group(s) by stripping prefix {prefix!r}"
    )
    return config


def write_config(config, output_path):
    """Write YAML atomically so a crash never leaves a truncated config."""
    tmp_path = output_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            yaml.dump(
                config,
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )
        os.replace(tmp_path, output_path)
    except (OSError, yaml.YAMLError) as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        logging.error(f"Failed to write config file: {e}")
        raise


def main():
    setup_logging()

    output_dir = resolve_path(CONFIG["output_dir"])
    os.makedirs(output_dir, exist_ok=True)

    # 1. Fetch Main Config
    main_url = CONFIG["main_url"]
    main_content = fetch_content(main_url)

    if not main_content:
        logging.error("Failed to fetch main subscription.")
        sys.exit(1)

    try:
        config = yaml.safe_load(main_content)
        logging.info("Main subscription fetched and parsed.")
    except Exception as e:
        logging.error(f"Failed to parse main subscription: {e}")
        sys.exit(1)

    if not isinstance(config, dict):
        logging.error("Main subscription did not parse to a YAML mapping.")
        sys.exit(1)

    # 2. Apply configured rule-providers (overrides upstream rules)
    apply_rule_config(config)

    # 3. Download Rule Providers
    logging.info("Downloading rule-providers...")
    download_rule_providers(config)

    # 4. Fetch Extra Proxies (Concurrently)
    logging.info("Fetching extra proxies...")

    lb_urls = list(CONFIG["lb_urls"])
    auto_urls = list(CONFIG["auto_urls"])

    current_date = probe_date()
    for entry in CONFIG["date_based_url_templates"]:
        date_part = current_date.strftime(entry["date_format"])
        auto_urls.insert(0, entry["url"].format(date=date_part))

    lb_proxies = fetch_and_process_subscriptions(lb_urls)
    logging.info(f"Fetched {len(lb_proxies)} unique proxies for Load Balancer.")

    auto_proxies = fetch_and_process_subscriptions(auto_urls)
    logging.info(f"Fetched {len(auto_proxies)} unique proxies for Auto Select.")

    # 5. Merge and Finalize
    final_config = merge_proxies_to_config(config, lb_proxies, auto_proxies)
    prune_group_references(final_config)

    # 6. Strip the upstream prefix from proxy-group names
    strip_group_name_prefix(final_config, CONFIG.get("group_name_prefix", ""))

    output_path = os.path.join(output_dir, "clash.yml")
    try:
        write_config(final_config, output_path)
        logging.info(f"Successfully wrote config to {output_path}")
    except (OSError, yaml.YAMLError):
        sys.exit(1)


if __name__ == "__main__":
    main()
