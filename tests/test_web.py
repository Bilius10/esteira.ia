import pytest
from pathlib import Path

def test_index_html_title():
    file_path = Path("web/index.html")
    with open(file_path, 'r') as f:
        content = f.read()
    assert "Esteira.ia" in content

def test_index_html_logo():
    file_path = Path("web/index.html")
    with open(file_path, 'r') as f:
        content = f.read()
    assert "Esteira.ia" in content