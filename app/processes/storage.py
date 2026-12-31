"""Remoção do que uma run ou uma descoberta deixa em disco.

São **dois públicos**, de propósito separados:

* **runs** (``remove_workspace``/``remove_run``): o clone da esteira de código tem imagem
  Docker e container, então a limpeza passa por ``docker_ops.reclaim`` e
  ``docker_ops.remove_images`` antes de apagar a pasta;
* **descobertas** (``remove_discovery_workspace``/``remove_discovery``): a descoberta só tem o
  clone **só leitura** da fase do Arquiteto e os anexos — nunca imagem nem container.

Misturar os dois caminhos seria arrastar o Docker para onde ele nunca esteve, por isso a
descoberta tem funções próprias em vez de reusar as da run.
"""
from __future__ import annotations

import shutil

from app import config
from app.processes import docker_ops


def remove_workspace(task_id: str) -> None:
    """Apaga o clone e a imagem. Os artefatos continuam disponíveis na UI."""
    workspace = config.WORKSPACES_DIR / task_id
    if workspace.exists():
        docker_ops.reclaim(docker_ops.image_tag(task_id), workspace)
        shutil.rmtree(workspace, ignore_errors=True)
    docker_ops.remove_images(task_id)


def remove_run(task_id: str) -> None:
    remove_workspace(task_id)
    shutil.rmtree(config.RUNS_DIR / task_id, ignore_errors=True)


def remove_discovery_workspace(discovery_id: str) -> None:
    """Apaga o clone só leitura da descoberta, **sem tocar no Docker**.

    O clone da fase do Arquiteto (``data/workspaces/<discovery_id>``) é raso, de uma branch só,
    e existe apenas para o agente **ler** o código: ele nunca virou imagem, nunca rodou em
    container e nunca recebeu commit. Por isso aqui não há ``docker_ops.reclaim`` nem
    ``docker_ops.remove_images`` — arrastar essas chamadas para uma descoberta significaria
    procurar (e no limite remover) imagem que jamais foi construída.

    É esta função que ``discoveries`` chama ao fim da fase 2 e no DELETE da descoberta. Ela é
    idempotente: workspace que não existe mais é um no-op silencioso (``ignore_errors``).
    """
    shutil.rmtree(config.WORKSPACES_DIR / discovery_id, ignore_errors=True)


def remove_discovery(discovery_id: str) -> None:
    """Apaga tudo o que a descoberta deixou em disco: o clone só leitura e os anexos.

    Equivale a ``remove_run`` para a descoberta — ``data/workspaces/<id>`` mais
    ``data/runs/<id>`` (onde ficam os anexos) —, mas **sem nenhuma chamada a ``docker_ops``**,
    porque a descoberta não tem imagem nem container para recuperar.
    """
    remove_discovery_workspace(discovery_id)
    shutil.rmtree(config.RUNS_DIR / discovery_id, ignore_errors=True)
