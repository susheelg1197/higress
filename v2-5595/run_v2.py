#!/usr/bin/env python3
"""V2 of higress#5595: abort and timeout legs through a real Envoy and Redis.

usage: run_v2.py LABEL WASM OUT_DIR [POLICY]
Needs Docker Compose and HIGRESS_GATEWAY_IMAGE, HTTPBIN_IMAGE, REDIS_IMAGE.
Prints one line per policy, leg and repeat, and writes all raw output to OUT_DIR.
"""
import json, os, pathlib, subprocess, sys, time, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
REQUESTS, REPEATS = 10, 3
REDIS = {"serviceFQDN": "redis.static", "servicePort": 6379}
POLICIES = {
    "global_least_request": {"lb_type": "endpoint", "lb_policy": "global_least_request",
                             "lb_config": {**REDIS, "timeout": 500}},
    "rate_limited": {"lb_type": "endpoint", "lb_policy": "global_least_request",
                     "lb_config": {**REDIS, "timeout": 500, "maxRequestCount": 1}},
    "prefix_cache": {"lb_type": "endpoint", "lb_policy": "prefix_cache",
                     "lb_config": {**REDIS, "timeout": 500}},
    "cluster_metrics": {"lb_type": "cluster", "lb_policy": "cluster_metrics",
                        "lb_config": {**REDIS, "mode": "AdaptiveScore",
                                      "service_list": ["svc-a", "svc-b"],
                                      "cluster_header": "x-higress-target-cluster",
                                      "global_inflight_enabled": True,
                                      "global_inflight_timeout": 500}},
}
# leg: (pause in ms, client limit in s)
LEGS = {"A control": (0, 10), "B abort": (400, 0.1), "C timeout": (1500, 10), "E frozen": (0, 10)}
# Leg E freezes the Redis container for 1.5 s, so its unread commands run afterwards.
# Leg D runs alone: with maxRequestCount 1, some requests get a 429.


def cluster(name, hosts, port, redis=False):
    c = {"name": name, "connect_timeout": "5s", "type": "STRICT_DNS", "dns_lookup_family": "V4_ONLY",
         "load_assignment": {"cluster_name": name, "endpoints": [{"lb_endpoints": [
             {"endpoint": {"address": {"socket_address": {"address": h, "port_value": port}}}} for h in hosts]}]}}
    if redis:
        c["typed_extension_protocol_options"] = {"envoy.filters.network.redis_proxy": {
            "@type": "type.googleapis.com/envoy.extensions.filters.network.redis_proxy.v3.RedisProtocolOptions"}}
    return c


def lds_config(plugin):
    by_header = plugin["lb_type"] == "cluster"
    target = {"cluster_header": "x-higress-target-cluster"} if by_header else {"cluster": "httpbin"}
    http = "type.googleapis.com/envoy.extensions.filters."
    return {"version_info": "1", "resources": [{"@type": "type.googleapis.com/envoy.config.listener.v3.Listener", "name": "verification", "address": {"socket_address": {"address": "0.0.0.0", "port_value": 10000}},
                "filter_chains": [{"filters": [{"name": "envoy.filters.network.http_connection_manager", "typed_config": {
                    "@type": http + "network.http_connection_manager.v3.HttpConnectionManager", "stat_prefix": "ingress",
                    "access_log": [{"name": "stdout", "typed_config": {
                        "@type": "type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog",
                        "log_format": {"text_format_source": {"inline_string":
                            "ACCESS leg=%REQ(X-LEG)% code=%RESPONSE_CODE% flags=%RESPONSE_FLAGS% upstream=%UPSTREAM_HOST% ms=%DURATION%\n"}}}}],
                    "route_config": {"name": "local", "virtual_hosts": [{"name": "all", "domains": ["*"], "routes": [
                        {"name": "route-a", "match": {"prefix": "/"}, "route": {**target, "prefix_rewrite": "/anything/"}}]}]},
                    "http_filters": [
                        {"name": "envoy.filters.http.wasm", "typed_config": {"@type": http + "http.wasm.v3.Wasm", "config": {
                            "name": "ai-load-balancer", "root_id": "",
                            "configuration": {"@type": "type.googleapis.com/google.protobuf.StringValue", "value": json.dumps(plugin)},
                            "vm_config": {"vm_id": "ai-load-balancer", "runtime": "envoy.wasm.runtime.v8",
                                          "code": {"local": {"filename": "/etc/envoy/main.wasm"}}}}}},
                        {"name": "envoy.filters.http.router", "typed_config": {"@type": http + "http.router.v3.Router"}}]}}]}]}]}


def envoy_config():
    return {
        "node": {"id": "v2", "cluster": "v2"},
        # The listener is loaded after the clusters, as with a control plane. Otherwise the
        # plugin starts before the Redis cluster exists and its first Redis init fails.
        "dynamic_resources": {"lds_config": {"path_config_source": {"path": "/etc/envoy/lds.yaml"}}},
        "admin": {"address": {"socket_address": {"address": "0.0.0.0", "port_value": 9901}}},
        "static_resources": {
            "clusters": [cluster("httpbin", ["httpbin-a", "httpbin-b"], 8080), cluster("svc-a", ["httpbin-a"], 8080),
                         cluster("svc-b", ["httpbin-b"], 8080), cluster("outbound|6379||redis.static", ["redis"], 6379, True)]}}


def main(label, wasm, out, only=None):
    out = pathlib.Path(out).resolve(); out.mkdir(parents=True, exist_ok=True)
    failed = False
    for policy, plugin in POLICIES.items():
        if only and policy != only: continue
        case = out / f"{label}-{policy}"; case.mkdir(exist_ok=True)
        (case / "lds.yaml").write_text(json.dumps(lds_config(plugin), indent=2))
        (case / "envoy.yaml").write_text(json.dumps(envoy_config(), indent=2))  # JSON is valid YAML
        env = {**os.environ, "CASE_DIR": str(case), "WASM_PATH": str(pathlib.Path(wasm).resolve())}
        dc = ["docker", "compose", "-p", "higress-5595", "-f", str(HERE / "compose.yaml")]
        def sh(*a, **k): return subprocess.run([*dc, *a], env=env, text=True, capture_output=True, **k)
        def redis(*a): return sh("exec", "-T", "redis", "redis-cli", *a, check=True).stdout.strip()
        try:
            sh("up", "-d", check=True)
            for _ in range(60):
                try:
                    if urllib.request.urlopen("http://127.0.0.1:9901/ready", timeout=2).status == 200: break
                except OSError: time.sleep(1)
            else: raise SystemExit(f"{label} {policy}: Envoy did not become ready\n" + sh("logs", "envoy").stdout[-3000:])
            time.sleep(3)
            for leg, (pause, limit) in ({"D 429": (0, 10)} if policy == "rate_limited" else LEGS).items():
                for rep in range(1, REPEATS + 1):
                    redis("FLUSHALL")
                    log = open(case / f"monitor-{leg[0]}{rep}.txt", "w")
                    mon = subprocess.Popen([*dc, "exec", "-T", "redis", "redis-cli", "MONITOR"], env=env, stdout=log)
                    time.sleep(1)
                    if leg[0] == "E": sh("pause", "redis", check=True)
                    if pause: redis("CLIENT", "PAUSE", str(pause), "ALL")
                    curls = [subprocess.Popen(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code} %{exitcode}\n", "--max-time", str(limit),
                        "-H", "content-type: application/json", "-H", f"x-leg: {leg[0]}{rep}", "http://127.0.0.1:10000/v1/chat/completions",
                        "-d", json.dumps({"model": "m", "messages": [{"role": "user", "content": f"hi {i}"}]})],
                        text=True, stdout=subprocess.PIPE) for i in range(REQUESTS)]
                    if leg[0] == "E":
                        time.sleep(1.5); sh("unpause", "redis", check=True)
                    codes = [c.communicate()[0].strip() for c in curls]
                    time.sleep(3)
                    mon.terminate(); mon.wait(); log.close()
                    hashes = [k for k in redis("KEYS", "higress:*").splitlines() if k and redis("TYPE", k) == "hash"]
                    raw = {k: redis("HGETALL", k).split() for k in hashes}
                    total = sum(int(v) for f in raw.values() for v in f[1::2])
                    pending = [k for k in redis("KEYS", "*:pending:*").splitlines() if k and redis("GET", k).startswith("selected:")]
                    text = (case / f"monitor-{leg[0]}{rep}.txt").read_text()
                    evals = [l for l in text.splitlines() if '"eval"' in l.lower() and "lua]" not in l]
                    releases = sum("local choice" in l for l in evals)
                    row = {"variant": label, "policy": policy, "leg": leg, "repeat": rep, "sum": total, "pending": len(pending),
                           "selection_evals": len(evals) - releases, "release_evals": releases, "curl": codes, "raw": raw}
                    with open(out / "results.jsonl", "a") as f: f.write(json.dumps(row) + "\n")
                    print(f"{label:9}{policy:22}{leg:11}#{rep} sum={total:3} pending={len(pending)} selection_evals={len(evals)-releases} "
                          f"release_evals={releases} curl={sorted(set(codes))}", flush=True)
                    if (label == "fixed" and (total or pending)) or (leg[0] == "D" and (total or not any(c.startswith("429") for c in codes))): failed = True
                    if leg[0] in "AD" and len(evals) - releases != REQUESTS: failed = True
        finally:
            (case / "envoy.log").write_text(sh("logs", "--no-color", "envoy").stdout)
            sh("down", "--volumes", "--remove-orphans")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main(*sys.argv[1:5])
