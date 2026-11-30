#!/usr/bin/env python3
"""sysup — daemon de atualizações sequenciais (pacman -> flatpak -> yay).

Uso:
    sysup.py daemon          roda em foreground (systemd --user)
    sysup.py gui             abre o painel GTK4
    sysup.py start|pause|resume|cancel|skip|quit|status
    sysup.py selftest        testa parsing/estado sem tocar nos pacotes
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    CONFIG_FILE,
    HISTORY_FILE,
    LIB_DIR,
    LOG_DIR,
    SOCKET_FILE,
    STATE_FILE,
    STAGES,
    analyze_line,
    atomic_json,
    elapsed,
    ensure_dirs,
    fmt_bytes,
    fmt_duration,
    load_config,
    load_json,
    load_state,
    new_state,
    new_stats,
    save_config,
)

# ---------------------------------------------------------------------------
# Modo demo: simula a saída dos três gerenciadores para testar o painel.
# ---------------------------------------------------------------------------
DEMO_SCRIPTS: dict[str, str] = {
    "pacman": """
import time
steps = [
 (0.6, ':: Synchronizing package databases...'),
 (0.5, ' core                  197,0 KiB   420 KiB/s 00:00 [######################] 100%'),
 (0.5, ' extra                1842,3 KiB  1,20 MiB/s 00:01 [######################] 100%'),
 (0.6, ':: Starting full system upgrade...'),
 (0.5, 'resolving dependencies...'),
 (0.5, 'Packages (4) firefox-145.0-1 linux-6.18.1-1 mesa-25.3.0-1 zlib-1.3.2-1'),
 (0.5, 'Total Download Size:   24,76 MiB'),
 (0.6, '(1/4) Checking keys in keyring                     [######################] 100%'),
 (0.7, ' firefox-145.0-1-any.pkg.tar.zst   9,80 MiB  8,1 MiB/s 00:01 [##########] 100%'),
 (0.7, ' linux-6.18.1-1-x86_64.pkg.tar.zst 12,10 MiB  7,4 MiB/s 00:02 [##########] 100%'),
 (0.6, '(2/4) Downloading Package Files...'),
 (0.6, '(3/4) Installing firefox                           [######################] 100%'),
 (0.6, '(4/4) Installing linux                             [######################] 100%'),
]
for delay, line in steps:
    time.sleep(delay)
    print(line, flush=True)
""",
    "flatpak": """
import time
steps = [
 (0.6, 'Looking for updates…'),
 (0.5, 'Info: looking for remotes...'),
 (0.7, '1. org.mozilla.firefox   145.0.1 → 146.0'),
 (0.7, '2. org.gimp.GIMP         3.0.4 → 3.2.0'),
 (0.7, '3. com.spotify.Client    1.2.60 → 1.2.70'),
 (0.6, 'Installing updates...'),
 (0.7, '1. delta org.mozilla.firefox 12,4 MB'),
 (0.7, '2. delta org.gimp.GIMP 48,1 MB'),
 (0.6, 'Done.'),
]
for delay, line in steps:
    time.sleep(delay)
    print(line, flush=True)
""",
    "yay": """
import time
steps = [
 (0.6, ':: Synchronizing package databases...'),
 (0.5, ':: Starting full system upgrade...'),
 (0.7, '-> Fetching PKGBUILDs from AUR...'),
 (0.7, '-> Building visual-studio-code-bin (1.104.0-1)'),
 (0.8, '-> Building cachyos-kernel-tools (1.2.3-1)'),
 (0.6, 'Packages (2) visual-studio-code-bin-1.104.0-1 cachyos-kernel-tools-1.2.3-1'),
 (0.6, 'Total Download Size:    8,42 MiB'),
 (0.7, '(1/2) Installing visual-studio-code-bin            [######################] 100%'),
 (0.7, '(2/2) Installing cachyos-kernel-tools              [######################] 100%'),
]
for delay, line in steps:
    time.sleep(delay)
    print(line, flush=True)
""",
}


def send_notification(title: str, body: str, enabled: bool = True) -> None:
    if not enabled:
        return
    try:
        subprocess.run(
            ["notify-send", "-a", "sysup", "-i", "software-update-available-symbolic", title, body],
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class Daemon:
    def __init__(self, demo: bool = False) -> None:
        ensure_dirs()
        self.demo = demo
        self.config = load_config()
        self.state = load_state()
        self.lock = threading.RLock()
        self.current: subprocess.Popen[str] | None = None
        self.pause_flag = False
        self.action: str | None = None  # "cancel" | "skip" | None
        self.active = False
        self.shutdown = threading.Event()

    # --- estado -------------------------------------------------------------
    def publish(self) -> None:
        with self.lock:
            now = time.time()
            for name in STAGES:
                self.state["stages"][name]["elapsed"] = elapsed(self.state["stages"][name], now)
            self.state["elapsed"] = elapsed(self.state, now)
            atomic_json(STATE_FILE, self.state)

    def patch_stage(self, name: str, **values: Any) -> None:
        with self.lock:
            self.state["stages"][name].update(values)
            self.publish()

    def recover_stale(self) -> None:
        """Se o daemon morreu no meio de uma execução, marca como interrompido."""
        with self.lock:
            if self.state["phase"] not in ("running", "paused"):
                return
            now = time.time()
            for name in STAGES:
                stage = self.state["stages"][name]
                if stage["status"] in ("running", "paused"):
                    stage["status"] = "interrupted"
                    stage["finished_at"] = now
                    stage["paused_at"] = None
                    stage["error"] = "Daemon reiniciado durante a execução"
            self.state["phase"] = "done"
            self.state["paused_at"] = None
            self.state["finished_at"] = now
            self.state["message"] = "Execução anterior interrompida."
            self.current = None
            self.publish()

    # --- comandos -----------------------------------------------------------
    def start(self, trigger: str = "manual") -> tuple[bool, str]:
        with self.lock:
            if self.active:
                return False, "Já existe uma atualização em andamento."
            self.active = True
        threading.Thread(target=self.pipeline, args=(trigger,), daemon=True, name="sysup-pipeline").start()
        return True, "Atualização iniciada."

    def pause(self) -> tuple[bool, str]:
        with self.lock:
            if not self.active or self.state["phase"] not in ("running", "queued"):
                return False, "Nada em andamento para pausar."
            now = time.time()
            self.pause_flag = True
            self.state["phase"] = "paused"
            self.state["paused_at"] = now
            self.state["message"] = "Pausado pelo usuário."
            stage = self.state["stages"].get(self.state["current_stage"])
            if stage and stage["status"] == "running":
                stage["status"] = "paused"
                stage["paused_at"] = now
            self.publish()
        # Não usamos SIGSTOP: congelar o pacman mantém /var/lib/pacman/db.lck
        # preso e quebra a próxima etapa. A pausa é cooperativa: a etapa atual
        # termina e o pipeline espera antes de iniciar a seguinte.
        return True, "Pausado (a etapa atual termina antes de parar)."

    def resume(self) -> tuple[bool, str]:
        with self.lock:
            if not self.pause_flag:
                return False, "Não estava pausado."
            now = time.time()
            self.pause_flag = False
            if self.state["paused_at"]:
                self.state["paused_total"] += now - self.state["paused_at"]
                self.state["paused_at"] = None
            for stage in self.state["stages"].values():
                if stage["status"] == "paused" and stage["paused_at"]:
                    stage["paused_total"] += now - stage["paused_at"]
                    stage["paused_at"] = None
                    stage["status"] = "running"
            self.state["phase"] = "running"
            self.state["message"] = "Retomando atualização..."
            self.publish()
        return True, "Retomado."

    def cancel(self) -> tuple[bool, str]:
        with self.lock:
            if not self.active:
                return False, "Nada em andamento para cancelar."
            self.action = "cancel"
            self.pause_flag = False
            self.state["message"] = "Cancelando..."
            proc = self.current
            self.publish()
        if proc and proc.poll() is None:
            self._terminate(proc)
        return True, "Cancelamento solicitado."

    def skip(self) -> tuple[bool, str]:
        with self.lock:
            if not self.active or not self.state["current_stage"]:
                return False, "Não há etapa atual para pular."
            self.action = "skip"
            self.pause_flag = False
            self.state["message"] = f"Pulando {self.state['current_stage']}..."
            proc = self.current
            self.publish()
        if proc and proc.poll() is None:
            self._terminate(proc)
        return True, "Pulando etapa atual."

    def quit(self) -> tuple[bool, str]:
        self.cancel()
        self.shutdown.set()
        return True, "Encerrando daemon."

    def set_config(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        if not isinstance(cfg, dict):
            return False, "Configuração inválida."
        merged = load_config()
        for key, value in cfg.items():
            if key == "enabled" and isinstance(value, dict):
                merged["enabled"].update({k: bool(v) for k, v in value.items() if k in STAGES})
            elif key in merged:
                merged[key] = value
        save_config(merged)
        with self.lock:
            self.config = merged
        return True, "Preferências salvas."

    def dispatch(self, command: str, payload: Any = None) -> tuple[bool, str, Any]:
        if command == "start":
            ok, msg = self.start("manual")
        elif command == "pause":
            ok, msg = self.pause()
        elif command == "resume":
            ok, msg = self.resume()
        elif command == "cancel":
            ok, msg = self.cancel()
        elif command == "skip":
            ok, msg = self.skip()
        elif command == "quit":
            ok, msg = self.quit()
        elif command == "setconfig":
            ok, msg = self.set_config(payload if isinstance(payload, dict) else {})
        elif command == "status":
            return True, "ok", self.snapshot()
        else:
            ok, msg = False, f"Comando desconhecido: {command}"
        return ok, msg, self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            now = time.time()
            state = json.loads(json.dumps(self.state))
            for stage in state["stages"].values():
                stage["elapsed"] = elapsed(stage, now)
            state["elapsed"] = elapsed(state, now)
            return {"state": state, "config": self.config, "demo": self.demo}

    # --- servidor de controle ----------------------------------------------
    def serve_control(self) -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        SOCKET_FILE.unlink(missing_ok=True)
        server.bind(str(SOCKET_FILE))
        os.chmod(SOCKET_FILE, 0o600)
        server.listen(8)
        server.settimeout(0.4)
        try:
            while not self.shutdown.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self.handle_client, args=(conn,), daemon=True).start()
        finally:
            server.close()
            SOCKET_FILE.unlink(missing_ok=True)

    def handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(3)
            data = b""
            while b"\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            request = json.loads(data.decode("utf-8", "replace").split("\n", 1)[0] or "{}")
            ok, msg, extra = self.dispatch(str(request.get("cmd", "")), request.get("config"))
            response = {"ok": ok, "message": msg, "extra": extra}
        except Exception as exc:  # nunca derruba o daemon por causa de um cliente
            response = {"ok": False, "message": f"Erro no comando: {exc}", "extra": None}
        try:
            conn.sendall(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError:
            pass
        finally:
            conn.close()

    def send_command(self, command: str, payload: Any = None) -> dict[str, Any]:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(str(SOCKET_FILE))
                request = {"cmd": command}
                if payload is not None:
                    request["config"] = payload
                client.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
                data = b""
                while b"\n" not in data:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                return json.loads(data.decode("utf-8", "replace"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "message": f"Não consegui falar com o daemon: {exc}", "extra": None}

    # --- pipeline -----------------------------------------------------------
    def substeps(self, name: str) -> list[tuple[str, list[str]]]:
        if self.demo:
            return [(f"{name} (demo)", [sys.executable, "-c", DEMO_SCRIPTS[name]])]
        if name == "pacman":
            return [("pacman -Syu", ["sudo", "-n", "pacman", "-Syu", "--noconfirm"])]
        if name == "flatpak":
            return [
                ("flatpak --user", ["flatpak", "update", "--user", "-y", "--noninteractive"]),
                ("flatpak --system", ["sudo", "-n", "flatpak", "update", "--system", "-y", "--noninteractive"]),
            ]
        cmd = ["yay", "-Syu", "--noconfirm"]
        if self.config.get("yay_devel"):
            cmd.append("--devel")
        return [("yay -Syu", cmd)]

    @staticmethod
    def _signal_group(proc: subprocess.Popen[str], sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            try:
                proc.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass

    @classmethod
    def _terminate(cls, proc: subprocess.Popen[str]) -> None:
        # SIGINT é a saída graciosa: o pacman/yay remove o db.lck sozinho.
        # SIGTERM/SIGKILL deixam o lock órfão e quebram a próxima etapa.
        cls._signal_group(proc, signal.SIGINT)
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        cls._signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        cls._signal_group(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        cls._cleanup_pacman_lock()

    @staticmethod
    def _cleanup_pacman_lock() -> None:
        """Remove apenas um db.lck órfão, nunca um lock em uso."""
        lock = Path("/var/lib/pacman/db.lck")
        if not lock.exists():
            return
        for name in ("pacman", "yay", "pacdiff"):
            try:
                if subprocess.run(["pgrep", "-x", name], capture_output=True, check=False).returncode == 0:
                    return
            except OSError:
                pass
        try:
            subprocess.run(
                ["sudo", "-n", "/usr/bin/rm", "-f", str(lock)],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def run_command(self, stage_name: str, label: str, cmd: list[str]) -> tuple[int, str | None]:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        log_path = LOG_DIR / f"{stage_name}.log"
        stats = new_stats()
        stats["detail"] = label
        error_text: str | None = None

        display_cmd = " ".join(cmd).replace("\n", " ")[:200] if not self.demo else "modo demo"
        with open(log_path, "a", encoding="utf-8", errors="replace", buffering=1) as log:
            stamp = time.strftime("%d/%m/%Y %H:%M:%S")
            log.write(f"\n===== {stamp} | {label} | {display_cmd} =====\n")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    bufsize=1,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                error_text = f"Não foi possível executar {label}: {exc}"
                log.write(error_text + "\n")
                self.patch_stage(stage_name, error=error_text, detail=error_text)
                return 127, error_text

            with self.lock:
                self.current = proc
                self.state["stages"][stage_name]["pid"] = proc.pid
                self.publish()

            def reader() -> None:
                last = 0.0
                assert proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    log.write(line + "\n")
                    analyze_line(stage_name, line, stats)
                    now = time.time()
                    if now - last >= 0.12:
                        last = now
                        with self.lock:
                            stage = self.state["stages"][stage_name]
                            stage.update(
                                lines=stats["lines"],
                                items=stats["items"],
                                total=stats["total"],
                                bytes=stats["bytes"],
                                expected_bytes=stats["expected_bytes"],
                                detail=stats["detail"],
                                error=stats["error"],
                            )
                            self.publish()
                with self.lock:
                    stage = self.state["stages"][stage_name]
                    stage.update(
                        lines=stats["lines"],
                        items=stats["items"],
                        total=stats["total"],
                        bytes=stats["bytes"],
                        expected_bytes=stats["expected_bytes"],
                        detail=stats["detail"],
                        error=stats["error"],
                        pid=None,
                    )
                    self.publish()

            thread = threading.Thread(target=reader, daemon=True, name=f"sysup-reader-{stage_name}")
            thread.start()

            while proc.poll() is None:
                if self.action in ("cancel", "skip"):
                    self._terminate(proc)
                    break
                if self.pause_flag:
                    time.sleep(0.2)
                else:
                    time.sleep(0.08)
            thread.join(timeout=2)
            code = proc.returncode if proc.returncode is not None else -1
            with self.lock:
                self.current = None
                self.state["stages"][stage_name]["exit_code"] = code
                self.publish()
            if stats["error"]:
                error_text = stats["error"]
            if code not in (0, None) and not error_text:
                error_text = f"{label} terminou com código {code}"
            if error_text and re.search(
                r"password is required|not in the sudoers|not allowed to execute", error_text, re.I
            ):
                error_text = "sudoers não instalado — rode ~/.local/lib/sysup/install.sh uma vez"
                self.patch_stage(stage_name, error=error_text, detail=error_text)
            if code != 0:
                log.write(f"[sysup] {error_text or 'falha'}\n")
                if stage_name in ("pacman", "yay"):
                    self._cleanup_pacman_lock()
            return code, error_text

    def run_stage(self, name: str) -> bool:
        with self.lock:
            stage = self.state["stages"][name]
            stage.update(
                status="running",
                started_at=time.time(),
                finished_at=None,
                paused_at=None,
                paused_total=0.0,
                elapsed=0.0,
                exit_code=None,
                lines=0,
                items=0,
                total=0,
                bytes=0,
                expected_bytes=0,
                detail="Iniciando...",
                error=None,
            )
            self.state["current_stage"] = name
            self.state["message"] = f"Atualizando {name}..."
            self.publish()

        all_ok = True
        first_error: str | None = None
        for label, cmd in self.substeps(name):
            while self.pause_flag and not self.action:
                time.sleep(0.2)
            if self.action:
                break
            code, error = self.run_command(name, label, cmd)
            if code != 0:
                all_ok = False
                first_error = first_error or error
            if self.action:
                break

        with self.lock:
            stage = self.state["stages"][name]
            stage["finished_at"] = time.time()
            stage["elapsed"] = elapsed(stage, stage["finished_at"])
            stage["paused_at"] = None
            if self.action == "cancel":
                stage["status"] = "cancelled"
                stage["detail"] = "Cancelado pelo usuário"
            elif self.action == "skip":
                stage["status"] = "skipped"
                stage["detail"] = "Pulado pelo usuário"
            elif all_ok:
                stage["status"] = "success"
                stage["detail"] = "Concluído sem erros"
            else:
                stage["status"] = "failed"
                stage["detail"] = "Falhou"
                stage["error"] = first_error
            self.state["current_stage"] = None
            self.publish()
        if self.action == "skip":
            self.action = None
        return all_ok

    def pipeline(self, trigger: str) -> None:
        try:
            with self.lock:
                self.state = new_state()
                self.state["run_id"] = time.strftime("%Y%m%d-%H%M%S")
                self.state["phase"] = "running"
                self.state["trigger"] = trigger
                self.state["started_at"] = time.time()
                self.state["message"] = "Iniciando atualizações..."
                self.action = None
                self.pause_flag = False
                self.publish()

            for name in STAGES:
                with self.lock:
                    if self.action == "cancel":
                        for rest in STAGES[STAGES.index(name):]:
                            rest_stage = self.state["stages"][rest]
                            if rest_stage["status"] == "pending":
                                rest_stage["status"] = "cancelled"
                                rest_stage["detail"] = "Cancelado pelo usuário"
                        break
                    if not self.config["enabled"].get(name, True):
                        stage = self.state["stages"][name]
                        stage["status"] = "skipped"
                        stage["detail"] = "Desativado nas preferências"
                        self.publish()
                        continue
                self.run_stage(name)

            with self.lock:
                finished = time.time()
                statuses = {name: self.state["stages"][name]["status"] for name in STAGES}
                cancelled = self.action == "cancel" or "cancelled" in statuses.values()
                failed = [n for n in STAGES if statuses[n] == "failed"]
                ok_count = sum(1 for n in STAGES if statuses[n] == "success")
                self.state["phase"] = "cancelled" if cancelled else "done"
                self.state["finished_at"] = finished
                self.state["paused_at"] = None
                self.state["paused_total"] = 0.0
                self.state["elapsed"] = elapsed(self.state, finished)
                if cancelled:
                    self.state["message"] = f"Cancelado. {ok_count}/{len(STAGES)} etapas concluídas."
                elif failed:
                    self.state["message"] = f"Concluído com erro em: {', '.join(failed)}."
                else:
                    self.state["message"] = f"Tudo pronto! {ok_count}/{len(STAGES)} etapas concluídas."
                self.action = None
                self.pause_flag = False
                self.publish()
                self.save_history(trigger, statuses)

            if self.config.get("notify"):
                failed = [n for n in STAGES if self.state["stages"][n]["status"] == "failed"]
                if self.state["phase"] == "cancelled":
                    send_notification("sysup — cancelado", self.state["message"])
                elif failed:
                    send_notification("sysup — atenção", self.state["message"])
                else:
                    send_notification("sysup — atualização concluída", self.state["message"])
        except Exception as exc:  # último recurso: nunca deixa o estado travado
            with self.lock:
                self.state["phase"] = "done"
                self.state["message"] = f"Erro interno: {exc}"
                self.state["finished_at"] = time.time()
                self.publish()
        finally:
            with self.lock:
                self.active = False
                self.current = None

    def save_history(self, trigger: str, statuses: dict[str, str]) -> None:
        record = {
            "run_id": self.state["run_id"],
            "trigger": trigger,
            "started_at": self.state["started_at"],
            "finished_at": self.state["finished_at"],
            "elapsed": self.state.get("elapsed", 0),
            "phase": self.state["phase"],
            "message": self.state["message"],
            "stages": [
                {
                    "name": name,
                    "status": statuses[name],
                    "elapsed": self.state["stages"][name]["elapsed"],
                    "items": self.state["stages"][name]["items"],
                    "total": self.state["stages"][name]["total"],
                    "bytes": self.state["stages"][name]["bytes"],
                    "lines": self.state["stages"][name]["lines"],
                }
                for name in STAGES
            ],
        }
        history = load_json(HISTORY_FILE, [])
        if not isinstance(history, list):
            history = []
        history.insert(0, record)
        keep = int(self.config.get("keep_history", 50) or 50)
        atomic_json(HISTORY_FILE, history[: max(1, keep)])

    # --- loop principal -----------------------------------------------------
    def run(self) -> None:
        ensure_dirs()
        self.recover_stale()
        threading.Thread(target=self.serve_control, daemon=True, name="sysup-control").start()

        def on_signal(signum: int, _frame: Any) -> None:
            self.cancel()
            self.shutdown.set()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        if self.config.get("auto_run"):
            delay = max(1, int(self.config.get("start_delay", 45) or 45))
            threading.Timer(delay, lambda: self.start("auto")).start()

        while not self.shutdown.wait(0.5):
            pass


def selftest() -> int:
    from common import fmt_bytes, fmt_duration

    stats = new_stats()
    samples = [
        ":: Starting full system upgrade...",
        "Packages (3) foo-1-1 bar-2-2 baz-3-3",
        "Total Download Size:   24,76 MiB",
        " firefox-145.0-1-any.pkg.tar.zst   9,80 MiB  8,1 MiB/s 00:01 [##########] 100%",
        "(2/3) Installing foo                       [##########] 100%",
        "error: failed to prepare transaction",
    ]
    for line in samples:
        analyze_line("pacman", line, stats)
    assert stats["total"] == 3, stats
    assert stats["items"] == 2, stats
    assert stats["expected_bytes"] == int(24.76 * 1024**2), stats
    assert stats["bytes"] == int(9.80 * 1024**2), stats
    assert stats["error"] and "failed" in stats["error"], stats
    assert fmt_bytes(1536) == "1,5 KiB", fmt_bytes(1536)
    assert fmt_duration(83) == "1m 23s", fmt_duration(83)
    ensure_dirs()
    atomic_json(STATE_FILE, new_state())
    print("sysup selftest: OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="sysup")
    parser.add_argument("command", nargs="?", default="daemon")
    parser.add_argument("--demo", action="store_true", help="simula a saída (sem mexer nos pacotes)")
    args = parser.parse_args()

    demo = args.demo or os.environ.get("SYSUP_DEMO") == "1"

    if args.command == "selftest":
        return selftest()
    if args.command == "daemon":
        Daemon(demo=demo).run()
        return 0
    if args.command == "gui":
        os.execv(sys.executable, [sys.executable, str(LIB_DIR / "gui.py")] + (["--demo"] if demo else []))

    daemon = Daemon(demo=args.demo)
    response = daemon.send_command(args.command)
    print(response.get("message", ""))
    if args.command == "status" and response.get("extra"):
        print(json.dumps(response["extra"], ensure_ascii=False, indent=2))
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
