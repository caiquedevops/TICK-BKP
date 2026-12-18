"""Ponto de entrada seguro do TICK-BKP no Linux.

É executado com `python -I` (modo isolado): a pasta atual, PYTHONPATH e os
pacotes do usuário não entram na busca de módulos. Assim um arquivo como
`json.py` na pasta onde o comando foi digitado não pode ser executado no lugar
do módulo verdadeiro. Só a pasta `src/` da ferramenta é adicionada.
"""

import os
import sys

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [_SRC] + [p for p in sys.path if p and os.path.abspath(p) not in (_HERE, os.getcwd())]

from linux.menu import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
