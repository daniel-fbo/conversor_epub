# Conversor EPUB

Ferramenta de linha de comando que junta os capítulos de um mangá em um EPUB por volume, com as páginas preparadas para a tela do Kindle: tons de cinza, sem margem e no tamanho do aparelho.

A divisão em volumes e as capas vêm do MangaDex. O programa não baixa capítulos: você fornece as imagens.

## Como rodar

É preciso ter Python 3.10 ou mais novo.

```bash
git clone https://github.com/daniel-fbo/conversor_epub.git
cd conversor_epub
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
python main.py "pasta/do/manga"
```

A pasta do mangá deve ter uma subpasta por capítulo, com o número no nome:

```
Meu Mangá/
├── Capítulo 1/
│   ├── 01.jpg
│   └── 02.jpg
└── Capítulo 2/
    └── 01.jpg
```

A divisão encontrada fica salva em `volumes.json`, dentro da pasta do mangá. Se algo vier errado, edite o arquivo e rode de novo.

## Opções principais

| Opção | O que faz |
|---|---|
| `--plano` | mostra a divisão em volumes, sem gerar nada |
| `-o`, `--saida` | escolhe onde salvar os EPUBs |
| `-t`, `--titulo` | informa o título, se a pasta tiver outro nome |
| `--aparelho` | `kindle11` (padrão) ou `paperwhite11` |
| `--ltr` | leitura da esquerda para a direita |
| `--duplas` | trata páginas duplas: `ambos`, `dividir` ou `girar` |
| `--sem-capas` | não baixa as capas |

`python main.py --help` mostra todas.

## Testes

```bash
python -m unittest discover tests
```

## O que aprendi

- Gerar um EPUB 3 de layout fixo: metadados, sumário e empacotamento em ZIP.
- Preparar imagens para e-ink com Pillow: tons de cinza, corte de margem e redimensionamento.
- Dividir o processamento das páginas entre processos com `ProcessPoolExecutor`.
