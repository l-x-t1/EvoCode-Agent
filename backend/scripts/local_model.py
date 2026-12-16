"""Optional local inference on Windows x64. Pinned assets stay under ignored data/."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path
import subprocess
import time
import zipfile

import httpx

ROOT = Path(__file__).resolve().parents[1] / "data" / "inference"
MODEL = "qwen2.5-coder-7b-instruct-q4_k_m.gguf"
ENGINE = "llama-b13267-bin-win-vulkan-x64.zip"
VISION = "Qwen3VL-2B-Instruct-Q4_K_M.gguf"
PROJECTOR = "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf"
EMBED = "Qwen3-Embedding-0.6B-Q8_0.gguf"
VISION_REPO = "https://modelscope.cn/models/Qwen/Qwen3-VL-2B-Instruct-GGUF/resolve/master/"
EMBED_REPO = "https://modelscope.cn/models/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/master/"
ASSETS = {
    VISION: (VISION_REPO + VISION, 1107409952, "089d75c52f4b7ffc56ba998ffc50aae89fcafc755f9e7208aacca281dca6c2ae"),
    PROJECTOR: (VISION_REPO + PROJECTOR, 445053216, "f9a68fabba69c3b81e153367b2c7521030b0fa8bb0de400c9599c8e6725f9c82"),
    EMBED: (EMBED_REPO + EMBED, 639150592, "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439"),
    ENGINE: ("https://github.com/ggml-org/llama.cpp/releases/download/b13267/" + ENGINE,
             30464615, "c07a71bc3bfd1c7a62aa722c28ca2ee8dae03c10e4435b5590739302065d0800"),
    MODEL: ("https://modelscope.cn/models/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/master/" + MODEL,
            4683073536, "509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c"),
}


def verified(path, digest):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest() == digest


def fetch(name, workers):
    url, size, digest = ASSETS[name]
    path = ROOT / name
    if path.exists() and verified(path, digest):
        return
    partial = path.with_suffix(".part")
    block = 16 * 1024 * 1024
    if not partial.exists():
        for stale in ROOT.glob(name + ".*.done"):
            stale.unlink()
        with partial.open("xb") as f:
            f.truncate(size)

    def download(start):
        end = min(start + block, size) - 1
        marker = ROOT / (name + "." + str(start) + ".done")
        if marker.exists() and partial.exists():
            return
        for i in range(8):
            try:
                with httpx.stream("GET", url, headers={"Range": f"bytes={start}-{end}"},
                                  timeout=60, trust_env=False, follow_redirects=True) as r:
                    if r.status_code != 206 or r.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                        raise ValueError(f"HTTP {r.status_code}, invalid range")
                    with partial.open("r+b") as f:
                        f.seek(start)
                        for buf in r.iter_bytes(262144):
                            f.write(buf)
                        if f.tell() != end+1:
                            raise ValueError("short read")
                marker.touch()
                return
            except (httpx.HTTPError, ValueError) as exc:
                print(name, start, type(exc).__name__, str(exc) if isinstance(exc, ValueError) else "", flush=True)
                if i == 7:
                    raise RuntimeError("Download interrupted, rerun fetch") from None
                time.sleep(i+1)

    with ThreadPoolExecutor(workers) as pool:
        for i, _ in enumerate(pool.map(download, range(0, size, block))):
            if i % 16 == 0:
                print(name, min(size, (i+1)*block)//1048576, "MiB", flush=True)
    if not verified(partial, digest):
        for marker in ROOT.glob(name + ".*.done"):
            marker.unlink()
        raise ValueError("SHA256 mismatch, discard unverified blocks and rerun fetch")
    partial.replace(path)
    print(name, "SHA256 verified", flush=True)


SERVICES = {
    "code": (MODEL, "qwen2.5-coder-7b", "18088", "12288", []),
    "vision": (VISION, "qwen3-vl-2b", "18089", "4096", ["--mmproj", str(ROOT / PROJECTOR)]),
    "embed": (EMBED, "qwen3-embedding", "18090", "4096", ["--embedding", "--pooling", "last", "-ub", "2048"]),
}


def main(args):
    ROOT.mkdir(parents=True, exist_ok=True)
    name, alias, port, ctx, flags = SERVICES[args.service]
    needed = [ENGINE, name] + ([PROJECTOR] if args.service == "vision" else [])
    if args.action == "fetch":
        for asset in needed:
            fetch(asset, args.workers)
        return
    if not all((ROOT / asset).exists() and verified(ROOT / asset, ASSETS[asset][2]) for asset in needed):
        raise ValueError("Missing files or SHA256 mismatch. Run fetch for the selected service.")
    folder = ROOT / ("b13267-" + args.service)
    with zipfile.ZipFile(ROOT / ENGINE) as archive:
        archive.extractall(folder)
    server = next(folder.rglob("llama-server.exe"))
    layers = "0" if args.cpu or args.service == "embed" else "99"
    if args.cpu and args.service == "vision":
        flags = [*flags, "--no-mmproj-offload"]
    raise SystemExit(subprocess.call([str(server), "-m", str(ROOT / name), "--alias", alias,
        "--host", "127.0.0.1", "--port", port, "-ngl", layers, "-c", ctx, "-np", "1",
        "--no-webui", "--no-warmup", "-b", "2048" if args.service == "embed" else "256",
        *([] if args.service == "embed" else ["-ub", "128"]), *flags, *(["--log-disable"] if not args.verbose else [])], cwd=server.parent))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["fetch", "serve"])
    parser.add_argument("--service", choices=SERVICES, default="code")
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--verbose", action="store_true", help="diagnostics only with non-sensitive inputs")
    parser.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    main(parser.parse_args())
