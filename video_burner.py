#!/usr/bin/env python3
"""
Orquestrador automático do processo de queima de legendas em vídeos

Este script automatiza todo o fluxo de processamento de vídeos com legendas:
1. processor.py → sanitize_base.py → adjust_base_times.py
2. split_video.py → process_chunks.py → merge_chunks.py

Usage:
  python3 video_burner.py <directory_prefix> [options]

Examples:
  python3 video_burner.py onibus     # Processa todas as pastas onibusXXX
  python3 video_burner.py onibus138  # Processa apenas onibus138
  python3 video_burner.py amor       # Processa todas as pastas amor*
  python3 video_burner.py onibus --upload-drive  # Com upload para Drive
  python3 video_burner.py onibus --cleanup  # Com limpeza automática
  python3 video_burner.py onibus --upload-drive --drive-folder-id 123456789

Funcionamento:
  1. Encontra todas as pastas que começam com o prefixo especificado
  2. Para cada pasta, verifica se já foi processada (_merged.mp4 existe)
  3. Se não foi processada, executa todo o fluxo:
     - processor.py → sanitize_base.py → adjust_base_times.py
     - split_video.py → process_chunks.py → merge_chunks.py
  4. Faz upload opcional para Google Drive
  5. Limpa arquivos temporários (opcional)

Características:
  - IDÉMPOTENTE: Pode ser executado múltiplas vezes
  - RESUMÍVEL: Continua de onde parou se interrompido
  - VERBOSE: Mostra progresso detalhado de cada etapa
  - SEGURO: Não sobrescreve arquivos já processados

Requisitos:
  - Todos os scripts Python devem estar no mesmo diretório
  - Diretório assets/ deve existir com as pastas de vídeos
  - FFmpeg deve estar instalado
  - Python 3.6+ com dependências necessárias
  - Para upload no Google Drive: pip install requests
"""

import argparse
import subprocess
import sys
import os
from pathlib import Path
from typing import List, Optional
import time


class VideoBurner:
    def __init__(self, verbose: bool = True):
        self.verbose = verbose
        self.assets_dir = Path("assets")
        self.scripts = [
            "processor.py",
            "sanitize_base.py",
            "adjust_base_times.py",
            "split_video.py",
            "process_chunks.py",
            "merge_chunks.py"
        ]
        # Try to use venv Python if available
        self.python_executable = self._get_python_executable()
    
    def _get_python_executable(self) -> str:
        """Get Python executable, using system Python (venv will be added to PYTHONPATH)"""
        # Always use system Python, we'll add venv to PYTHONPATH in run_script
        return sys.executable
        
    def log(self, message: str, level: str = "INFO"):
        """Log message with timestamp"""
        if self.verbose:
            timestamp = time.strftime("%H:%M:%S")
            print(f"[{timestamp}] [{level}] {message}")
    
    def find_directories(self, prefix: str, exact: bool = False) -> List[Path]:
        """Find directories in assets/ matching the name.

        - exact=False (padrão): todas as pastas que começam com ``prefix`` (batch).
        - exact=True: apenas a pasta cujo nome é exatamente ``prefix`` (individual).
        """
        if not self.assets_dir.exists():
            self.log(f"Diretório assets/ não encontrado!", "ERROR")
            return []

        if exact:
            target = self.assets_dir / prefix
            if target.is_dir() and not target.name.endswith("_sub"):
                return [target]
            self.log(f"Pasta exata '{prefix}' não encontrada em assets/", "WARNING")
            return []

        directories = []
        for item in self.assets_dir.iterdir():
            # final/source/text são pastas de apoio em assets/, não assets.
            if (item.is_dir() and item.name.startswith(prefix)
                    and not item.name.endswith("_sub")
                    and item.name not in ("final", "source", "text")):
                directories.append(item)

        directories.sort(key=lambda x: x.name)
        return directories
    
    def is_processed(self, directory: Path) -> bool:
        """Check if directory has been processed (contains _merged.mp4)"""
        # Check for _merged.mp4 in the main directory
        merged_file = directory / "_merged.mp4"
        if merged_file.exists():
            return True
        
        # Check for *_merged.mp4 in the _sub directory
        sub_dir = self.assets_dir / f"{directory.name}_sub"
        if sub_dir.exists():
            for merged_file in sub_dir.glob("*_merged.mp4"):
                return True
        
        return False

    def extract_audio(self, directory: Path) -> bool:
        """Extrai o áudio do vídeo original para ``<asset>/<asset>.mp3``.

        Opção "Extrair audio no assets/final" (EXTRACT_AUDIO=1): o clean-up leva
        esse mp3 para assets/final/. Idempotente, e uma falha só
        avisa — o áudio é um extra, não motivo para parar o pipeline.
        """
        name = directory.name
        out = directory / f"{name}.mp3"
        if out.exists() and out.stat().st_size > 0:
            self.log(f"Áudio já extraído: {out.name}")
            return True

        video = directory / f"{name}.mp4"
        if not video.exists():
            cands = [m for m in sorted(directory.glob("*.mp4"))
                     if not any(s in m.name for s in
                                ("_chromecast", "_merged", "_processed", "_chunk"))]
            video = cands[0] if len(cands) == 1 else None
        if video is None:
            self.log(f"Extrair áudio: vídeo original de {name} não encontrado "
                     f"(ou ambíguo) — pulando", "WARNING")
            return False

        # Grava num .part e renomeia no fim: uma interrupção não deixa um mp3
        # truncado que pareça pronto (e seria pulado pela checagem acima).
        tmp = out.with_name(out.name + ".part")
        self.log(f"Extraindo áudio: {video.name} → {out.name}")
        r = subprocess.run(
            ["ffmpeg", "-i", str(video), "-vn", "-c:a", "libmp3lame", "-q:a", "2",
             "-f", "mp3", "-y", str(tmp)],
            capture_output=True, text=True,
        )
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            self.log(f"Falha ao extrair o áudio de {name}: {r.stderr[-300:]}", "WARNING")
            return False
        tmp.rename(out)
        self.log(f"✓ Áudio extraído: {out.name} ({out.stat().st_size / 1e6:.1f} MB)")
        return True

    def run_script(self, script: str, directory: str, args: List[str] = None) -> bool:
        """Run a Python script with the given directory and arguments"""
        if args is None:
            args = []
        
        cmd = [self.python_executable, script, directory] + args
        self.log(f"Executando: {' '.join(cmd)}")
        
        # Add venv to PYTHONPATH if it exists
        env = os.environ.copy()
        venv_site_packages = Path("venv/lib")
        if venv_site_packages.exists():
            # Find the python version directory
            for py_dir in venv_site_packages.iterdir():
                if py_dir.is_dir() and py_dir.name.startswith("python"):
                    site_packages = py_dir / "site-packages"
                    if site_packages.exists():
                        current_path = env.get("PYTHONPATH", "")
                        if current_path:
                            env["PYTHONPATH"] = f"{site_packages.absolute()}:{current_path}"
                        else:
                            env["PYTHONPATH"] = str(site_packages.absolute())
                        break
        
        try:
            # Special handling for scripts that benefit from real-time output
            if script in ["processor.py", "adjust_base_times.py", "sanitize_base.py", "split_video.py", "process_chunks.py", "merge_chunks.py", "dub_audio.py"]:
                return self.run_script_realtime(cmd, env)
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=Path.cwd(),
                env=env
            )
            
            if result.returncode == 0:
                self.log(f"✓ {script} executado com sucesso")
                if result.stdout and self.verbose:
                    print(f"  Output: {result.stdout.strip()}")
                return True
            else:
                self.log(f"✗ {script} falhou com código {result.returncode}", "ERROR")
                if result.stderr:
                    print(f"  Error: {result.stderr.strip()}")
                return False
                
        except Exception as e:
            self.log(f"✗ Erro ao executar {script}: {e}", "ERROR")
            return False
    
    def run_script_realtime(self, cmd: List[str], env: dict = None) -> bool:
        """Run a script with real-time output display"""
        if env is None:
            env = os.environ.copy()
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
                cwd=Path.cwd(),
                env=env
            )
            
            # Read output line by line and display in real-time
            while True:
                line = process.stdout.readline()
                if not line and process.poll() is not None:
                    break
                if line:
                    print(line.rstrip())
            
            # Wait for process to complete
            return_code = process.wait()
            
            if return_code == 0:
                self.log(f"✓ {cmd[2]} executado com sucesso")
                return True
            else:
                self.log(f"✗ {cmd[2]} falhou com código {return_code}", "ERROR")
                return False
                
        except Exception as e:
            self.log(f"✗ Erro ao executar {cmd[2]}: {e}", "ERROR")
            return False
    
    def dub_mix(self, dir_name: str) -> bool:
        """Opção "Dublagem: queimar com dubmix" (DUB_MIX=1): mistura 50% de
        dublagem zh-TW no áudio do _merged.mp4. Roda antes do envio ao Drive.
        Idempotente (o merged ganha uma tag; o TTS fica em cache)."""
        if os.environ.get("DUB_MIX") != "1":
            return True
        self.log(f"Dublagem: dubmix no merged de {dir_name}")
        if not self.run_script("dub_audio.py", dir_name, ["--mix", "--no-upload"]):
            self.log(f"Falha no dubmix de {dir_name}", "ERROR")
            return False
        return True

    def dub_audio(self, dir_name: str) -> bool:
        """Opção "Dublagem: gerar audio separado" (DUB_AUDIO=1): gera
        <asset>_dub_zht.mp3 e, com DRIVE_UPLOAD ligado, o envia ao Drive junto
        do merged (marcador próprio <asset>_dub_drive.json)."""
        if os.environ.get("DUB_AUDIO") != "1":
            return True
        self.log(f"Dublagem: áudio separado de {dir_name}")
        if not self.run_script("dub_audio.py", dir_name):
            self.log(f"Falha na dublagem de {dir_name}", "ERROR")
            return False
        return True

    def process_directory(self, directory: Path, force: bool = False) -> bool:
        """Process a single directory through the complete pipeline"""
        dir_name = directory.name
        self.log(f"Processando diretório: {dir_name}")

        # Antes da retomada: assim um asset já processado também ganha o mp3.
        if os.environ.get("EXTRACT_AUDIO") == "1":
            self.extract_audio(directory)

        # Envio ao Drive: ligado por padrão; o subrim_manager exporta DRIVE_UPLOAD=0
        # quando o checkbox "Enviar para o drive" está desmarcado.
        drive_on = os.environ.get("DRIVE_UPLOAD", "1") != "0"

        # Retomada: se o merge já existe, NÃO pular o diretório. Com o envio ao
        # Drive ligado, verifica se o upload foi feito e, se não, retenta.
        if not force and self.is_processed(directory):
            # Dublagem antes do envio: o merged que sobe já sai com o dubmix.
            if not self.dub_mix(dir_name):
                return False
            if not drive_on:
                if not self.dub_audio(dir_name):
                    return False
                self.log(f"✓ {dir_name} já processado (envio ao Drive desativado)")
                return True
            self.log(f"Diretório {dir_name}: merge já existe — verificando envio ao Drive")
            if not self.run_script("merge_chunks.py", dir_name, ["--ensure-upload"]):
                self.log(f"Falha ao garantir o envio ao Drive para {dir_name}", "ERROR")
                return False
            if not self.dub_audio(dir_name):
                return False
            self.log(f"✓ {dir_name} já processado e enviado ao Drive")
            return True

        # Phase 1: Subtitle processing.
        # O processor gera o base.txt a partir do SRT (e é idempotente: retoma um
        # base parcial). Só pulamos o processor quando NÃO há SRT e já existe um
        # base — caso de um base.txt fornecido manualmente, sem legenda de origem —
        # ou quando o base está no formato do warehouse (<asset>_base.txt): é um
        # base completo trazido de volta para reprocessar, e o processor não o
        # reconhece (procura *secs_base.txt), então refaria tudo via LLM.
        # sanitize_base e adjust_base_times sempre rodam (são normalizações do base).
        self.log(f"Fase 1: Processamento de legendas para {dir_name}")

        srt_present = bool(list(directory.glob("*.srt")) + list(directory.glob("*.vtt")))
        has_base    = bool(list(directory.glob("*base.txt")))
        wh_base     = (directory / f"{dir_name}_base.txt").exists()
        skip_processor = not force and (wh_base or (has_base and not srt_present))

        if skip_processor and wh_base:
            self.log(f"  {dir_name}_base.txt (do warehouse) já existe — pulando apenas o processor")
        elif skip_processor:
            self.log(f"  Sem SRT e base.txt já existe — pulando apenas o processor")
        else:
            if not self.run_script("processor.py", dir_name):
                self.log(f"Falha no processor.py para {dir_name}", "ERROR")
                return False

        # O processor sai com 0 também quando PULA o diretório (para não abortar
        # lotes), então sucesso no exit code não garante que existe um base. Sem
        # essa checagem o erro só aparecia dois passos depois, como um
        # "Arquivo base.txt não encontrado" do sanitize_base — mensagem que
        # aponta para o lugar errado.
        if not list(directory.glob("*base.txt")):
            self.log(f"{dir_name} não tem base.txt após o processor — "
                     f"nada a processar (falta o SRT?). Pulando o diretório.", "ERROR")
            return False

        # sanitize_base ANTES do adjust_base_times: o sanitize remove linhas, e
        # depois do esticamento cada remoção deixava a legenda anterior parada
        # 1ms antes de uma que não existe mais — um buraco sem legenda na tela.
        if not self.run_script("sanitize_base.py", dir_name):
            self.log(f"Falha no sanitize_base.py para {dir_name}", "ERROR")
            return False

        if not self.run_script("adjust_base_times.py", dir_name):
            self.log(f"Falha no adjust_base_times.py para {dir_name}", "ERROR")
            return False

        # Phase 2: Video processing
        self.log(f"Fase 2: Processamento de vídeo para {dir_name}")

        if not self.run_script("split_video.py", dir_name):
            self.log(f"Falha no split_video.py para {dir_name}", "ERROR")
            return False

        if not self.run_script("process_chunks.py", dir_name):
            self.log(f"Falha no process_chunks.py para {dir_name}", "ERROR")
            return False

        if not self.run_script("merge_chunks.py", dir_name, ["--yes"]):
            self.log(f"Falha no merge_chunks.py para {dir_name}", "ERROR")
            return False

        # Verificar se o merge gerou o arquivo final.
        if not self.is_processed(directory):
            self.log(f"✗ {dir_name} processamento incompleto - _merged.mp4 não encontrado", "ERROR")
            return False

        if not self.dub_mix(dir_name):
            return False

        if not drive_on:
            if not self.dub_audio(dir_name):
                return False
            self.log(f"✓ {dir_name} processado com sucesso (envio ao Drive desativado)")
            return True

        # Phase 3: Envio ao Google Drive (etapa final, com verificação e retry).
        self.log(f"Fase 3: Envio ao Google Drive para {dir_name}")
        if not self.run_script("merge_chunks.py", dir_name, ["--ensure-upload"]):
            self.log(f"Falha no envio ao Drive para {dir_name}", "ERROR")
            return False
        if not self.dub_audio(dir_name):
            return False

        self.log(f"✓ {dir_name} processado e enviado ao Drive com sucesso!")
        return True
    
    def cleanup_directory(self, directory: Path) -> None:
        """Clean up temporary files in a directory"""
        dir_name = directory.name
        sub_dir = self.assets_dir / f"{dir_name}_sub"
        
        if sub_dir.exists():
            self.log(f"Limpando arquivos temporários em {sub_dir}")
            try:
                # Remove chunk files but keep the final merged video
                for file in sub_dir.glob("*_processed.mp4"):
                    file.unlink()
                    self.log(f"  Removido: {file.name}")
                
                # Remove concat file if exists
                concat_file = sub_dir / "concat_list.txt"
                if concat_file.exists():
                    concat_file.unlink()
                    self.log(f"  Removido: concat_list.txt")
                    
            except Exception as e:
                self.log(f"Erro durante limpeza: {e}", "WARNING")
    
    def upload_to_drive(self, directory: Path, drive_folder_id: Optional[str] = None) -> bool:
        """Upload processed video to Google Drive"""
        # This is a placeholder - would need to implement Google Drive API
        self.log(f"Upload para Google Drive não implementado ainda", "WARNING")
        return True
    
    def process_all(self, prefix: str, force: bool = False, cleanup: bool = False,
                   upload_drive: bool = False, drive_folder_id: Optional[str] = None,
                   exact: bool = False) -> None:
        """Process all directories matching the prefix (ou só a pasta exata se exact=True)."""
        if exact:
            self.log(f"Iniciando processamento individual: {prefix}")
        else:
            self.log(f"Iniciando processamento para prefixo: {prefix}")

        directories = self.find_directories(prefix, exact=exact)
        if not directories:
            self.log(f"Nenhuma pasta encontrada para '{prefix}' em assets/", "WARNING")
            return
        
        self.log(f"Encontradas {len(directories)} pastas para processar")
        
        successful = 0
        failed = 0
        
        for directory in directories:
            self.log(f"\n{'='*60}")
            self.log(f"Processando: {directory.name}")
            self.log(f"{'='*60}")
            
            if self.process_directory(directory, force):
                successful += 1
                
                # Cleanup if requested
                if cleanup:
                    self.cleanup_directory(directory)
                
                # Upload if requested
                if upload_drive:
                    self.upload_to_drive(directory, drive_folder_id)
            else:
                failed += 1
                self.log(f"Falha no processamento de {directory.name}", "ERROR")
        
        # Summary
        self.log(f"\n{'='*60}")
        self.log(f"RESUMO DO PROCESSAMENTO")
        self.log(f"{'='*60}")
        self.log(f"Total de pastas: {len(directories)}")
        self.log(f"Processadas com sucesso: {successful}")
        self.log(f"Falharam: {failed}")
        
        if failed > 0:
            self.log(f"Algumas pastas falharam no processamento", "WARNING")
            sys.exit(1)
        else:
            self.log(f"Todos os processamentos concluídos com sucesso!")


def main():
    parser = argparse.ArgumentParser(
        description="Orquestrador automático do processo de queima de legendas em vídeos",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemplos:
  python3 video_burner.py onibus     # Processa todas as pastas onibusXXX
  python3 video_burner.py onibus138  # Processa apenas onibus138
  python3 video_burner.py amor       # Processa todas as pastas amor*
  python3 video_burner.py onibus --upload-drive  # Com upload para Drive
  python3 video_burner.py onibus --cleanup  # Com limpeza automática
  python3 video_burner.py onibus --upload-drive --drive-folder-id 123456789

Funcionamento:
  1. Encontra todas as pastas que começam com o prefixo especificado
  2. Para cada pasta, verifica se já foi processada (_merged.mp4 existe)
  3. Se não foi processada, executa todo o fluxo:
     - processor.py → sanitize_base.py → adjust_base_times.py
     - split_video.py → process_chunks.py → merge_chunks.py
  4. Faz upload opcional para Google Drive
  5. Limpa arquivos temporários (opcional)

Características:
  - IDÉMPOTENTE: Pode ser executado múltiplas vezes
  - RESUMÍVEL: Continua de onde parou se interrompido
  - VERBOSE: Mostra progresso detalhado de cada etapa
  - SEGURO: Não sobrescreve arquivos já processados

Requisitos:
  - Todos os scripts Python devem estar no mesmo diretório
  - Diretório assets/ deve existir com as pastas de vídeos
  - FFmpeg deve estar instalado
  - Python 3.6+ com dependências necessárias
  - Para upload no Google Drive: pip install requests
        """
    )
    
    parser.add_argument(
        "directory_prefix",
        help="Prefixo das pastas a processar (ex: 'onibus', 'amor')"
    )
    
    parser.add_argument(
        "--force",
        action="store_true",
        help="Força reprocessamento mesmo se _merged.mp4 existir"
    )
    
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Remove arquivos temporários automaticamente após merge"
    )
    
    parser.add_argument(
        "--upload-drive",
        action="store_true",
        help="Faz upload automático para Google Drive após processamento"
    )
    
    parser.add_argument(
        "--drive-folder-id",
        help="ID da pasta do Google Drive para upload (opcional)"
    )
    
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Modo silencioso (menos output)"
    )

    parser.add_argument(
        "--exact",
        action="store_true",
        help="Processa apenas a pasta com o nome exato (individual), sem casar por prefixo"
    )

    args = parser.parse_args()

    # Create burner instance
    burner = VideoBurner(verbose=not args.quiet)

    # Process all directories
    burner.process_all(
        prefix=args.directory_prefix,
        force=args.force,
        cleanup=args.cleanup,
        upload_drive=args.upload_drive,
        drive_folder_id=args.drive_folder_id,
        exact=args.exact,
    )


if __name__ == "__main__":
    main()
