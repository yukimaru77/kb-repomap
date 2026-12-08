#!/usr/bin/env python3
"""Create and open repository KBs stored in user-selected Git repositories."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

import kb_codex
import kb_developer
import kb_store as store
from kb_items import DEFAULT_DEVELOPER_TEXT, REPO_MAP_HEADER, dump_items, load_items, load_session_items
import kb_api
from kb_api import COMPACTION_TYPES
from kb_fork_mint import CHARTER
from kb_source import source_address


ROOT = Path(__file__).resolve().parent
BUILD_ROOT = Path.home() / ".local/share/kb/builds"


def file_argument(value):
    return store.jsonl_filename(value if value.endswith((".json", ".jsonl")) else value + ".json")


def export_kb(args, config):
    """Read stored context for another client; never rebuild or launch a session."""
    loaded = store.session_kb(store.find_kb(config, args.name, args.store, filename=args.file))
    if getattr(args, "decrypted", False):
        # Plaintext for clients that do not carry compaction blobs; same text as `kb claude`.
        from kb_claude import build_context
        result = {
            "version": 2,
            "kind": "decrypted",
            "name": args.name,
            "store": loaded["store"]["name"],
            "store_revision": loaded["store_revision"],
            "file": loaded["jsonl"].name,
            "info": loaded["info"],
            "text": build_context(loaded, args.name, args.file),
        }
        print(json.dumps(result, ensure_ascii=False))
        return
    result = {
        "version": 1,
        "name": args.name,
        "store": loaded["store"]["name"],
        "store_revision": loaded["store_revision"],
        "file": loaded["jsonl"].name,
        "info": loaded["info"],
        "items": load_session_items(loaded["jsonl"], developer_text=loaded["developer_text"]),
    }
    print(json.dumps(result, ensure_ascii=False))


def unfinished_build(name):
    """Most recent build of `name` that checkpointed blobs but never produced kb.json."""
    root = BUILD_ROOT / name
    if not root.is_dir():
        return None
    candidates = [path for path in root.iterdir()
                  if (path / name / "state.json").is_file() and not (path / name / "kb.json").exists()]
    if not candidates:
        return None
    build_root = max(candidates, key=lambda path: (path / name / "state.json").stat().st_mtime)
    state = json.loads((build_root / name / "state.json").read_text())
    return {"root": build_root, "commit": state.get("commit"), "blobs": len(state.get("blobs", []))}


def rebuild(name, info, commit, config, previous=None, knowledge=None, *, build_root=None, workers=None):
    if build_root is None:
        build_root = BUILD_ROOT / name / uuid.uuid4().hex
        build_root.mkdir(parents=True)
    env = dict(os.environ, KB_REPOMAP_HOME=str(build_root))
    from kb_incremental import reuse_input
    reusable = reuse_input(previous, name, build_root)
    reuse_file = build_root / "reuse.json"
    if reusable:
        reuse_file.write_text(json.dumps(reusable, ensure_ascii=False))
        reuse_file.chmod(0o600)
    # Domain windows (config.windows.mode=domain): the stored layout is reused; without one the
    # build designs it, using the previous KB text as knowledge when available.
    windows_file = build_root / "windows.json"
    resumed_state = build_root / name / "state.json"
    resumed_windows = (json.loads(resumed_state.read_text()).get("windows")
                       if resumed_state.is_file() else None)
    if resumed_windows:
        # Resuming: keep exactly the layout the checkpointed blobs were compacted with, so new-file
        # placement cannot move files between finished windows.
        windows_file.write_text(json.dumps(resumed_windows, ensure_ascii=False))
    elif info.get("windows"):
        windows_file.write_text(json.dumps(info["windows"], ensure_ascii=False))
    window_args = ["--windows", str(windows_file)]
    if info.get("previous_windows") and not resumed_windows and not info.get("windows"):
        previous_file = build_root / "windows-previous.json"
        previous_file.write_text(json.dumps(info["previous_windows"], ensure_ascii=False))
        window_args += ["--windows-previous", str(previous_file)]
    elif knowledge and not info.get("windows"):
        knowledge_file = build_root / "windows-knowledge.txt"
        knowledge_file.write_text(knowledge, encoding="utf-8")
        knowledge_file.chmod(0o600)
        window_args += ["--windows-knowledge", str(knowledge_file)]
    if workers:
        window_args += ["--workers", str(workers)]
    command = [sys.executable, str(ROOT / "kb_repo_url.py"), info["repository_url"],
               *config.get("build_args", []), *window_args, "--name", name, "--ref", commit,
               "--workspace", str(build_root / "repos"), "--no-mint"]
    if reusable:
        command += ["--reuse-manifest", str(reuse_file)]
    for pattern in info.get("exclude", []):
        command += ["--exclude", pattern]
    if previous and not reusable:
        print("前回KBのパック対応情報が使えないため、全体を作り直します。", flush=True)
    subprocess.run(command, env=env, check=True)
    state = json.loads((build_root / name / "state.json").read_text())
    total = len([item for item in state.get("blobs", []) if item.get("type") in COMPACTION_TYPES])
    reused_count = state.get("reused_packs") or 0
    print(f"blob再利用: {reused_count}/{total} / RRで圧縮: {total - reused_count}", flush=True)
    items = [item for item in state.get("blobs") or state.get("base_items", [])
             if item.get("type") in COMPACTION_TYPES]
    if state.get("reused_packs") and not state.get("windows"):
        current_map = Path(state["repo_map"]).read_text(encoding="utf-8")
        items.append({"type": "message", "role": "user", "content": [{"type": "input_text",
            "text": REPO_MAP_HEADER + current_map}]})
    items.append({"type": "message", "role": "user",
                  "content": [{"type": "input_text", "text": CHARTER}]})
    snapshot = build_root / name / "kb.json"
    dump_items(snapshot, items)
    return snapshot


def should_rebuild(mode):
    if mode != "ask":
        return mode == "always"
    try:
        return input("基準ブランチに更新があります。KBを作り直しますか？ [y/N]: ").strip().lower() in {"y", "yes"}
    except EOFError:
        print("入力なし: 再作成せず、保存済みのKBで開始します。", file=sys.stderr)
        return False


def prompt_value(label, default=None):
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip() or default
    if not value:
        raise ValueError(f"{label}を入力してください")
    return value


def register(args, config):
    name = args.name or store.name_value(prompt_value("KB名"))
    source = getattr(args, "source", None)
    host, path = getattr(args, "host", None), getattr(args, "path", None)
    repository_url = source_address(source or (prompt_value("元Gitリポジトリ（URL / host:/絶対パス）") if not host and not path else None), host=host, path=path)
    branch = getattr(args, "branch", None) or prompt_value("基準ブランチ", "main")
    entries = config.setdefault("stores", [])
    for entry in entries:
        print(f"保存先 {entry['name']}: {entry['url']}")
    print("自分専用の保存先には、プライベートリポジトリを作成して使うことをおすすめします。")
    url = prompt_value("保存先GitリポジトリのURL", entries[0]["url"] if entries else None)
    selected = next((entry for entry in entries if entry["url"] == url), None)
    if selected is None:
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", url.rstrip("/").rsplit("/", 1)[-1]
                      .rsplit(":", 1)[-1].removesuffix(".git")).strip(".-") or "store"
        candidate = base
        number = 2
        while any(entry["name"] == candidate for entry in entries):
            candidate = f"{base}-{number}"
            number += 1
        selected = {"name": candidate, "url": url}
    info = {"repository_url": repository_url, "source_commit": None, "branch": branch}
    if getattr(args, "exclude", None):
        info["exclude"] = args.exclude
    revision = store.publish(selected, name, info, create_only=True)
    if selected not in entries:
        entries.append(selected)
        store.write_config(config)
    print(f"登録しました: {name} / store: {selected['name']} / {revision}")
    print(f"作成: kb create {name} --store {selected['name']}")


def previous_kb(config, name, selected, filename):
    """再利用元: 作成済みの同名ファイル、なければ latest.json。どちらもなければ None。"""
    for candidate in dict.fromkeys([filename, "latest.json"]):
        try:
            loaded = store.find_kb(config, name, selected, filename=candidate)
        except (ValueError, subprocess.CalledProcessError):
            continue
        if loaded.get("jsonl"):
            return loaded
    return None


def repository_developer_text(info, commit, repo=None, *, include_files=False):
    """DEFAULT_DEVELOPER_TEXT plus the source tree (tracked paths) at `commit`."""
    from kb_tree import render_tree
    if repo is None or store.git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode:
        repo = store.cached_repo(info["repository_url"], "sources")
        if store.git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode:
            store.git(repo, "fetch", "--quiet", "--no-tags", "origin", commit)
    paths = [path for path in store.git(repo, "ls-tree", "-r", "--name-only", "-z", commit).stdout.split("\0")
             if path]
    title = "Repository structure with files" if include_files else "Repository structure"
    heading = f"## {title} ({info['repository_url']}@{commit[:12]})"
    return f"{DEFAULT_DEVELOPER_TEXT}\n{heading}\n\n{render_tree(paths, include_files)}"


def default_developer_text(info, commit, repo=None, *, include_files=False):
    """The dev.txt written when a KB has none; guidance only if the tree is unavailable."""
    if info.get("source_kind") == "paper" or not info.get("repository_url") or not commit:
        return DEFAULT_DEVELOPER_TEXT
    try:
        return repository_developer_text(info, commit, repo, include_files=include_files)
    except Exception as error:  # never lose a finished KB build over the tree
        print(f"リポジトリ構成を取得できないため、dev.txtは案内文のみにします: {error}",
              file=sys.stderr, flush=True)
        return DEFAULT_DEVELOPER_TEXT


def developer_init(args, config):
    """`kb dev-init NAME`: (re)generate the default dev.txt without rebuilding the KB."""
    loaded = store.find_kb(config, args.name, args.store, download=False)
    info = loaded["info"]
    commit = store.source_revision(info)
    if info.get("source_kind") == "paper":
        text = DEFAULT_DEVELOPER_TEXT
    elif not commit:
        raise ValueError(f"KBは未作成です。kb create {args.name} で作成してください")
    else:
        text = repository_developer_text(info, commit, include_files=args.tree_files)
    revision = store.publish_developer(loaded["store"], args.name, text, overwrite=args.force)
    print(f"dev.txtを保存しました: {args.name}/dev.txt / store: {loaded['store']['name']} / {revision}",
          flush=True)
    return revision


def decrypt_after_publish(name, store_name, filename, config, *, enabled=True):
    """Also build the Claude plaintext after a KB is saved (default on).

    The KB itself is already published; a failed decrypt only prints a warning,
    and `kb decrypt NAME` can be re-run later.
    """
    if not enabled:
        print(f"Claude用の復号は省略しました（後で: kb decrypt {name}）", flush=True)
        return
    import argparse
    from kb_decrypt import decrypt
    args = argparse.Namespace(name=name, store=store_name, file=filename, rr_config=None,
                              rr_base_url=None, rr_key_file=None, rr_private_http=False)
    print(f"Claude用の復号を作成します: {name}/{filename}（省略するには --no-decrypt）", flush=True)
    try:
        decrypt(args, config)
    except Exception as error:  # noqa: BLE001 - the saved KB is still usable
        print(f"警告: Claude用の復号に失敗しました（KBは保存済み）: {error}。後で kb decrypt {name} を実行してください",
              file=sys.stderr, flush=True)


def window_knowledge(config, name, store_name, filename, previous=None):
    """Previous KB plaintext for the domain-window designer, or None when unavailable."""
    from kb_claude import build_context
    candidates = [previous] if previous else []
    if not candidates:
        found = previous_kb(config, name, store_name, filename)
        candidates = [found] if found else []
    for loaded in candidates:
        try:
            return build_context(loaded, name, loaded["jsonl"].name)
        except (ValueError, OSError, KeyError):
            continue
    return None


def create_kb(name, loaded, commit, config, filename="latest.json", *, previous=None, clean=False,
              tree_files=False, repartition=False, resume=False, workers=None):
    build_options = {}
    if resume:
        unfinished = unfinished_build(name)
        if unfinished is None or not unfinished["commit"]:
            raise ValueError(f"再開できる途中のビルドがありません: {name}")
        commit = unfinished["commit"]
        build_options["build_root"] = unfinished["root"]
        print(f"--resume: 途中のビルドを再開します（{unfinished['blobs']} blob作成済み、commit固定）: "
              f"{unfinished['root']}", flush=True)
    if workers:
        build_options["workers"] = workers
    print(f"KBを作成します: {name}@{commit} / store: {loaded['store']['name']}", flush=True)
    base_info = dict(loaded["info"])
    previous_windows = base_info.pop("windows", None) if repartition else None
    if previous_windows is not None:
        print("--repartition: 今のドメイン窓をもとに、窓を設計し直します。", flush=True)
    if clean:
        print("--clean: 前回blobを再利用せず全体を作り直します。", flush=True)
        previous = None
    elif previous is None and loaded.get("jsonl"):
        previous = loaded
    knowledge = None
    if previous_windows is not None:
        build_info = {**base_info, "previous_windows": previous_windows}
    else:
        build_info = base_info
    ignored_files = loaded.get("ignored_files") or []
    if ignored_files:
        # The store file is the single source; it is not copied into info.json.
        print(f"除外（{store.IGNORE_FILES}）: " + ", ".join(ignored_files), flush=True)
        build_info = {**build_info, "exclude": [*build_info.get("exclude", []), *ignored_files]}
    if not base_info.get("windows") and previous_windows is None:
        knowledge = window_knowledge(config, name, loaded["store"]["name"], filename, previous)
    jsonl = rebuild(name, build_info, commit, config, previous,
                    **({"knowledge": knowledge} if knowledge else {}), **build_options)
    info = {**base_info, "source_commit": commit}
    from kb_incremental import manifest_from_state
    state_file = jsonl.parent / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if state.get("windows"):
        info["windows"] = state["windows"]
    manifest = manifest_from_state(state) if state else None
    if manifest:
        info["pack_manifest"] = manifest
    else:
        info.pop("pack_manifest", None)
    # The build clone holds `commit`; the tree is only written if the store has no dev.txt.
    developer = default_developer_text(info, commit, jsonl.parent.parent / "repos" / name,
                                       include_files=tree_files)
    revision = store.publish(loaded["store"], name, info, jsonl, filename=filename,
                             default_developer_text=developer)
    print(f"KBを作成・保存しました: {name}/{filename} / {revision}", flush=True)
    return jsonl


def publish_paper(args, config):
    run = args.run.expanduser().resolve()
    manifest = json.loads((run / "manifest.json").read_text())
    developer_file = run / "dev.txt"
    developer_text = developer_file.read_text(encoding="utf-8") if developer_file.exists() else None
    from kb_paper import OFFICIAL_POLICY, official_paper_info
    if manifest.get('policy') == OFFICIAL_POLICY:
        info = official_paper_info(run,
            source_repository_url=getattr(args, 'source_repository_url', None),
            main_source_repository_url=getattr(args, 'main_source_repository_url', None))
        selected = store.configured_stores(config, args.store)[0]
        revision = store.publish(selected, args.name, info, run / 'kb.json', filename=args.file,
                                 developer_text=developer_text,
                                 default_developer_text=DEFAULT_DEVELOPER_TEXT)
        print(f"論文KBを保存しました: {args.name}/{args.file} / store: {selected['name']} / {revision}")
        return
    if getattr(args, 'source_repository_url', None) or getattr(args, 'main_source_repository_url', None):
        raise ValueError("出典URLの変更オプションは公式資料付き最終KBで使用してください")
    result = json.loads((run / "result.json").read_text())
    snapshot = run / "kb.json"
    items = load_items(snapshot)
    references, main = result["references"], result["main_blobs"]
    reference_blobs = result.get("reference_blobs", references)
    if (not isinstance(references, int) or not isinstance(main, int)
            or not isinstance(reference_blobs, int)
            or references < 1 or reference_blobs < 1 or main < 1 or len(items) != reference_blobs + main
            or result.get("items") != len(items)
            or any(item.get("type") not in COMPACTION_TYPES for item in items)):
        raise ValueError("paper-kbの完了結果とblob数が一致しません")
    source_hash = manifest["source_sha256"]
    if not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash):
        raise ValueError("paper-kbの入力ハッシュが不正です")
    source_git = manifest.get("source_git") or {}
    commit = source_git.get("source_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) or not source_git.get("repository_url"):
        raise ValueError("論文KBには元Gitリポジトリとコミットが必要です。新版paper-kbで出力を更新してください")
    info = {"source_kind": "paper", "source_sha256": source_hash,
            "repository_url": source_address(source_git["repository_url"]),
            "source_commit": commit, "branch": source_git.get("branch"),
            "subdir": source_git.get("subdir", "."),
            "references": references, "reference_blobs": reference_blobs, "main_blobs": main,
            "build": {key: manifest[key] for key in ("model", "effort", "budget", "chunk_tokens") if key in manifest}}
    store.verify_source_commit(info)
    selected = store.configured_stores(config, args.store)[0]
    revision = store.publish(selected, args.name, info, snapshot, filename=args.file,
                             developer_text=developer_text, default_developer_text=DEFAULT_DEVELOPER_TEXT)
    print(f"論文KBを保存しました: {args.name}/{args.file} / store: {selected['name']} / {revision}")


def launch(args, config):
    # Keep exec stdout exclusively for Codex output (including --json events).
    if hasattr(args, "native_args"):
        with contextlib.redirect_stdout(sys.stderr):
            return _launch(args, config)
    return _launch(args, config)


def codex_plaintext(loaded, name, filename):
    """The published plaintext Codex should read instead of the blobs, or None.

    KB_CODEX_KB=blobs keeps the compaction blobs. Any lookup failure also falls back to the blobs."""
    if os.environ.get("KB_CODEX_KB", "").lower() == "blobs":
        return None
    from kb_claude import codex_kb_text
    try:
        return codex_kb_text(loaded, name, filename)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError):
        return None


def _launch(args, config):
    additions = kb_developer.read_additions(args)
    loaded = store.find_kb(config, args.name, args.store, filename=args.file)
    info = loaded["info"]
    rebuilt = False
    print(f"KB: {args.name}/{args.file} / store: {loaded['store']['name']}", flush=True)
    paper = info.get("source_kind") == "paper"
    if paper:
        if info.get('paper_layout') == 'main-plus-official-resources':
            print(f"source: paper / SHA256 {info['source_sha256']} / 本論文blob {info['main_blobs']}個 / 公式資料 {info['official_resources']}件 / 公式blob {info['official_blobs']}個", flush=True)
        else:
            reference_blobs = info.get("reference_blobs", info["references"])
            print(f"source: paper / SHA256 {info['source_sha256']} / 引用資料 {info['references']}件 / 引用blob {reference_blobs}個 / 本論文blob {info['main_blobs']}個", flush=True)
        if args.rebuild == "always":
            raise ValueError("論文KBの再作成はpaper-kbを実行し、--publishで保存してください")
        if info.get("repository_url") and info.get("source_commit"):
            print(f"Git: {info['repository_url']}@{info['source_commit']} / {info.get('subdir', '.')}", flush=True)
            head = store.source_head(info) if info.get("branch") else info["source_commit"]
            if head != info["source_commit"]:
                print("元Gitに更新があります。保存済みの論文KBで開始します。更新する場合はpaper-kbで再作成・保存してください。", flush=True)
        else:
            print("旧形式の論文KBです。次回保存時にはGit入力から再作成してください。", flush=True)
    else:
        print(f"source: {info['repository_url']}@{info['source_commit']}", flush=True)
        head = store.source_head(info)
        if head == info["source_commit"]:
            print("KBは基準ブランチと同じcommitです。", flush=True)
        else:
            print(f"branch: {info['branch']} / KB: {info['source_commit'][:12]} → HEAD: {head[:12]}", flush=True)
            if should_rebuild(args.rebuild):
                create_kb(args.name, loaded, head, config, args.file, clean=getattr(args, "clean", False))
                # The rebuilt KB has its own sections; ignore-sections.txt applies to them.
                loaded = store.find_kb(config, args.name, loaded["store"]["name"], filename=args.file)
                rebuilt = True
            else:
                print("再作成せず、保存済みのKBで開始します。更新差分はセッションへ渡しません。", flush=True)
    loaded = store.session_kb(loaded)
    jsonl = loaded["jsonl"]
    kb_text = None if rebuilt else codex_plaintext(loaded, args.name, args.file)
    print("Codexへの渡し方: " + ("復号済み平文をuser messageで渡します" if kb_text is not None
                                  else "compaction blobをそのまま渡します"), flush=True)
    workspace = Path(args.workspace).expanduser().resolve()
    args.resolved_store = loaded["store"]["name"]
    developer = {}
    if loaded.get("developer_text") and loaded["developer_text"].strip():
        developer["developer_text"] = loaded["developer_text"]
        print(f"Developer instructions: {args.name}/dev.txt", flush=True)
    if additions:
        developer["developer_text"] = kb_developer.append_text(developer.get("developer_text"), additions)
    if kb_text is not None:
        developer["kb_text"] = kb_text
    if hasattr(args, "native_args"):
        from kb_native import run
        return run(args, config, jsonl, workspace, **developer)
    if getattr(args, "remote", False):
        from kb_native import run_legacy_remote
        return run_legacy_remote(args, config, jsonl, workspace, **developer)
    options = dict(developer)
    session_id = kb_codex.start_session(jsonl, workspace, args.name,
                                        full_access=not args.no_yolo, prompt=args.prompt, **options)
    print(f"session: {session_id}", flush=True)
    if args.session_only:
        return session_id
    if args.app:
        subprocess.run(["open", f"codex://threads/{session_id}"], check=True)
        return session_id
    command = ["codex", "resume", *kb_codex.config_flags()]
    if not args.no_yolo:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    command += ["-C", str(workspace), session_id]
    os.execvp(command[0], command)


def launch_pi(kb_argv, pi_args):
    """`kb NAME [--store S] [--file F] [--workspace DIR] pi [PI args...]`: start Pi with the pi-kb
    extension loading NAME into the first session, the same as running `/kb NAME` right after start."""
    parser = argparse.ArgumentParser(prog="kb NAME [KB options] pi [PI args...]", allow_abbrev=False)
    parser.add_argument("name", type=store.name_value)
    parser.add_argument("--store")
    parser.add_argument("--file")
    parser.add_argument("--workspace", default=".")
    args = parser.parse_args(kb_argv)
    command = ["pi", *pi_args]
    if any(value in ("--help", "-h", "--version", "-v") for value in pi_args):
        os.execvp(command[0], command)
        return
    # pi-kb parses this exactly like the arguments of its /kb command.
    autoload = [args.name]
    if args.store:
        autoload += ["--store", args.store]
    if args.file:
        autoload += ["--file", Path(args.file).stem]
    env = dict(os.environ, PI_KB_AUTOLOAD=" ".join(autoload))
    os.chdir(Path(args.workspace).expanduser().resolve())
    print(f"Pi を起動し、KB「{args.name}」を最初のセッションへ挿入します（pi-kb拡張が必要）", file=sys.stderr, flush=True)
    os.execvpe(command[0], command, env)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    management = {"register", "create", "dev-init", "store", "list", "publish", "publish-paper", "codex", "claude", "decrypt",
                  "ca-setup", "export"}
    if argv[:1] == ["--remote"] and argv[1:2] and argv[1] in ("codex", "claude"):
        # Resume a kb --remote session by its saved binding; the KB name is not needed.
        from kb_resume import main as resume
        raise SystemExit(resume(argv[1], argv[2:], store.read_config()))
    boundary = kb_developer.client_boundary(argv)
    if boundary is not None and argv[0] not in management and argv[boundary] == "codex":
        from kb_native import parse
        args = parse(argv)
        # Help/version are native operations and should work without a KB lookup.
        option_args = args.native_args[:args.native_args.index("--")] if "--" in args.native_args else args.native_args
        if any(value in ("--help", "-h", "--version", "-V") for value in option_args):
            os.execvp("codex", ["codex", *args.native_args])
            return
        code = launch(args, store.read_config())
        if args.remote:
            raise SystemExit(code)
        return code
    if boundary is not None and argv[0] not in management and argv[boundary] == "pi":
        return launch_pi(argv[:boundary], argv[boundary + 1:])
    if boundary is not None and argv[0] not in management and argv[boundary] == "claude":
        from kb_claude import start
        parser = argparse.ArgumentParser(prog="kb NAME [KB options] claude [CLAUDE args...]", allow_abbrev=False)
        parser.add_argument("name", type=store.name_value)
        parser.add_argument("--store")
        parser.add_argument("--file", default="latest.json", type=file_argument)
        parser.add_argument("--workspace", default=".")
        kb_developer.add_arguments(parser)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--remote", action="store_true",
                          help="ローカルのプロキシ経由で各リクエストのsystemにKBを挿入する")
        mode.add_argument("--session-only", action="store_true",
                          help="Claudeを起動せず、KB入りの新規セッション履歴を作る")
        args = parser.parse_args(argv[:boundary])
        args.claude_args = argv[boundary + 1:]
        if args.session_only and args.claude_args:
            parser.error("--session-only では claude の後に引数を指定できません")
        if any(value in ("--help", "-h", "--version") for value in args.claude_args):
            os.execvp("claude", ["claude", *args.claude_args])
            return
        if args.remote:
            from kb_claude_remote import start_remote
            raise SystemExit(start_remote(args, store.read_config()))
        return start(args, store.read_config())
    parser = argparse.ArgumentParser(prog="kb", epilog="起動: kb NAME [KB options] codex|claude|pi [client args...] / "
                                     "--remote の再開・フォーク: kb --remote codex resume|fork [ID] | "
                                     "kb --remote claude --resume ID [--fork-session]")
    commands = parser.add_subparsers(dest="command", required=True)
    registration = commands.add_parser("register", help="URL・ブランチ・保存先を対話登録")
    registration.add_argument("name", nargs="?", type=store.name_value, help="KB名（省略すると質問）")
    registration.add_argument("--source", help="元Git URLまたはローカルGitパス")
    registration.add_argument("--host", help="SSHマシン名（user@hostやSSH別名）")
    registration.add_argument("--path", help="SSH先のGitリポジトリ絶対パス")
    registration.add_argument("--branch", help="基準ブランチ（省略時は質問）")
    registration.add_argument("--exclude", action="append", metavar="PATTERN",
                              help="KBに入れないパス（先頭一致、または * を含むglob）。複数指定可")
    creation = commands.add_parser("create", help="登録済みKBを基準ブランチから作成・保存")
    creation.add_argument("name", type=store.name_value)
    creation.add_argument("--store")
    creation.add_argument("--clean", action="store_true", help="前回blobを再利用せず全体を作り直す")
    creation.add_argument("--windows", metavar="FILE",
                          help="ドメイン窓 [{name, rationale, files}] のJSONを指定して保存（config.windows.mode=domain）")
    creation.add_argument("--resume", action="store_true",
                          help="途中で止まった最新のビルドを、同じcommitのまま続きから再開する")
    creation.add_argument("--workers", type=int, help="この作成だけ並列compact数を上書きする")
    creation.add_argument("--repartition", action="store_true",
                          help="保存済みのドメイン窓を捨て、モデルに設計し直させる（config.windows.mode=domain）")
    exclusion = creation.add_mutually_exclusive_group()
    exclusion.add_argument("--exclude", action="append", metavar="PATTERN",
                           help="KBに入れないパス（先頭一致、または * を含むglob）。指定すると保存済みの一覧を置き換える")
    exclusion.add_argument("--no-exclude", action="store_true", help="保存済みの除外一覧を消す")
    creation.add_argument("--tree-files", action="store_true",
                          help="既定dev.txtのリポジトリ構成にファイルも含める（既定はディレクトリのみ）")
    dev_init = commands.add_parser("dev-init", help="既定のdev.txt（案内文＋作成commitのリポジトリ構成）を保存")
    dev_init.add_argument("name")
    dev_init.add_argument("--store")
    dev_init.add_argument("--force", action="store_true", help="既存のdev.txtを上書きする")
    dev_init.add_argument("--tree-files", action="store_true", help="リポジトリ構成にファイルも含める（既定はディレクトリのみ）")
    stores = commands.add_parser("store", help="保存先Gitリポジトリを管理")
    actions = stores.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("name", type=store.name_value)
    add.add_argument("url")
    add.add_argument("--branch")
    actions.add_parser("list")
    remove = actions.add_parser("remove")
    remove.add_argument("name")
    listing = commands.add_parser("list", help="保存先にあるKBを一覧表示")
    listing.add_argument("--store")
    exporting = commands.add_parser("export", help="保存済みKBのBlob列とdev.txtをJSONで出力（起動・再作成なし）")
    exporting.add_argument("name", type=store.name_value)
    exporting.add_argument("--store")
    exporting.add_argument("--file", default="latest.json", type=file_argument)
    exporting.add_argument("--decrypted", action="store_true",
                           help="Blobではなく復号済みKB本文とdev.txtを平文で出力")
    publish = commands.add_parser("publish", help="KB項目列と元データ情報を保存（旧JSONLも読込可）")
    publish.add_argument("name", type=store.name_value)
    publish.add_argument("--store")
    publish.add_argument("--repository-url", required=True)
    publish.add_argument("--source-commit", required=True)
    publish.add_argument("--branch", required=True)
    publish.add_argument("--kb", "--jsonl", dest="jsonl", metavar="PATH", type=Path, required=True)
    paper_publish = commands.add_parser("publish-paper", help="paper-kbの完成結果を共通保存先に保存")
    paper_publish.add_argument("name", type=store.name_value)
    paper_publish.add_argument("--run", type=Path, required=True)
    paper_publish.add_argument("--store")
    paper_publish.add_argument("--source-repository-url", help="公式資料入力の元commitを含む公開用Git URL（公式資料付き最終KB）")
    paper_publish.add_argument("--main-source-repository-url", help="本論文入力の元commitを含む公開用Git URL（公式資料付き最終KB）")
    decrypt_command = commands.add_parser("decrypt", help="blob数Nなら各波を2N並列で復元し、±2%%以内のblobは打ち切る")
    decrypt_command.add_argument("name", type=store.name_value)
    decrypt_command.add_argument("--store")
    kb_api.add_rr_arguments(decrypt_command)
    commands.add_parser("ca-setup", help="--remote のstealth方式で使うCAの場所と信頼登録の手順を表示")
    codex = commands.add_parser("codex", help="KBを取得して新規Codexセッションを起動")
    codex.add_argument("name", type=store.name_value)
    codex.add_argument("--store")
    codex.add_argument("--workspace", default=".")
    codex.add_argument("--rebuild", choices=("ask", "always", "never"), default="ask")
    codex.add_argument("--clean", action="store_true", help="再作成時に前回blobを再利用せず全体を作り直す")
    mode = codex.add_mutually_exclusive_group()
    mode.add_argument("--session-only", action="store_true")
    mode.add_argument("--app", action="store_true")
    codex.add_argument("--no-yolo", action="store_true")
    codex.add_argument("--prompt")
    kb_developer.add_arguments(codex)
    codex.add_argument("--remote", action="store_true", help="kbのローカルプロキシで推論時だけKBを挿入する")
    for command in (creation, publish, paper_publish):
        command.add_argument("--no-decrypt", action="store_true",
                             help="Claude用の復号（kb decrypt）を作成後に行わない（既定は行う）")
    for command in (creation, publish, paper_publish, codex, decrypt_command):
        command.add_argument("--file", default="latest.json", type=file_argument,
                             help="KBファイル名（.jsonは省略可、既定: latest.json、旧.jsonlも読込可、同名は上書き）")
    args = parser.parse_args(argv)
    if args.command == "ca-setup":
        from kb_stealth import ca_setup
        return ca_setup()
    config = store.read_config()
    if args.command == "register":
        register(args, config)
    elif args.command == "export":
        export_kb(args, config)
    elif args.command == "create":
        loaded = store.find_kb(config, args.name, args.store, download=False)
        if loaded["info"].get("source_kind") == "paper":
            raise ValueError("論文KBはpaper-kbで作成し、--publishで保存してください")
        if args.exclude:
            loaded["info"]["exclude"] = args.exclude
        elif args.no_exclude:
            loaded["info"].pop("exclude", None)
        if loaded["info"].get("exclude"):
            print("除外: " + ", ".join(loaded["info"]["exclude"]), flush=True)
        if args.windows:
            windows = json.loads(Path(args.windows).expanduser().read_text(encoding="utf-8"))
            if not isinstance(windows, list) or not all(isinstance(w, dict) and isinstance(w.get("files"), list)
                                                        for w in windows):
                raise ValueError("--windows はドメイン窓 [{name, rationale, files}] のJSON配列です")
            loaded["info"]["windows"] = windows
            print(f"ドメイン窓を指定: {len(windows)}窓", flush=True)
        previous = None if args.clean else previous_kb(config, args.name, args.store, args.file)
        create_kb(args.name, loaded, store.source_head(loaded["info"]), config, args.file,
                  previous=previous, clean=args.clean, tree_files=args.tree_files,
                  repartition=args.repartition, resume=args.resume, workers=args.workers)
        decrypt_after_publish(args.name, loaded["store"]["name"], args.file, config,
                              enabled=not args.no_decrypt)
    elif args.command == "dev-init":
        developer_init(args, config)
    elif args.command == "store":
        entries = config.setdefault("stores", [])
        if args.action == "add":
            entry = {"name": args.name, "url": args.url}
            if args.branch:
                entry["branch"] = args.branch
            existing = next((i for i, v in enumerate(entries) if v["name"] == args.name), None)
            if existing is None:
                entries.append(entry)
            else:
                entries[existing] = entry
            store.write_config(config)
        elif args.action == "remove":
            config["stores"] = [v for v in entries if v["name"] != args.name]
            store.write_config(config)
        for entry in config["stores"]:
            print(f"{entry['name']}\t{entry['url']}")
    elif args.command == "list":
        for entry in store.configured_stores(config, args.store):
            repo, revision, _ = store.sync_store(entry)
            for filename in store.git(repo, "ls-tree", "-r", "--name-only", "-z", revision).stdout.split("\0"):
                if filename.count("/") == 1 and (filename.endswith("/info.json") or filename.endswith(".info.json")):
                    info = json.loads(store.git(repo, "show", f"{revision}:{filename}").stdout)
                    commit = store.source_revision(info)
                    name, metadata = filename.split("/")
                    jsonl_name = "latest.json" if metadata == "info.json" else metadata.removesuffix(".info.json") + ".json"
                    if commit:
                        jsonl_name = store.snapshot_filename(repo, revision, name, jsonl_name)
                    branch = "paper" if info.get("source_kind") == "paper" else info["branch"]
                    print(f"{name}\t{entry['name']}\t{commit[:12] if commit else '未作成'}\t{branch}\t{jsonl_name}")
    elif args.command == "publish-paper":
        publish_paper(args, config)
        decrypt_after_publish(args.name, args.store, args.file, config, enabled=not args.no_decrypt)
    elif args.command == "publish":
        info = {"repository_url": args.repository_url, "source_commit": args.source_commit, "branch": args.branch}
        selected = store.configured_stores(config, args.store)[0]
        print(store.publish(selected, args.name, info, args.jsonl, filename=args.file))
        decrypt_after_publish(args.name, selected["name"], args.file, config, enabled=not args.no_decrypt)
    elif args.command == "codex":
        result = launch(args, config)
        if isinstance(result, int):
            raise SystemExit(result)
    elif args.command == "decrypt":
        from kb_decrypt import decrypt
        decrypt(args, config)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        detail = error.stderr or str(error)
        print(detail.decode(errors="replace") if isinstance(detail, bytes) else detail, file=sys.stderr)
        raise SystemExit(1)
    except (ValueError, RuntimeError, OSError, EOFError) as error:
        print(f"kb: {error}", file=sys.stderr)
        raise SystemExit(1)
