"""
Gera a figura do modelo entidade-relacionamento usada no TCC (Figura 2).

O esquema é lido dos próprios modelos SQLModel (app/models.py), e não
digitado à mão: assim a figura não fica desatualizada quando uma coluna nova
entra no código. Basta rodar de novo depois de mudar os modelos.

Uso:
    venv/bin/python scripts/gerar_figura_er.py saida.svg
    rsvg-convert -z 1 saida.svg -o "Figura 2 - Modelo ER.png"
"""
import sys
from html import escape

from sqlalchemy import BigInteger, Boolean, DateTime, Float, Integer, JSON, String
from sqlmodel import SQLModel

import app.models  # noqa: F401  (registra as tabelas no metadata)

FONTE = "Liberation Serif, Times New Roman, serif"
LARG_TABELA = 885
ALT_CAB = 85
ALT_LINHA = 49
MARGEM = 30


def tipo_sql(coluna) -> str:
    t = coluna.type
    if isinstance(t, BigInteger):
        return "BIGINT"
    if isinstance(t, Integer):
        return "INTEGER"
    if isinstance(t, Boolean):
        return "BOOLEAN"
    if isinstance(t, Float):
        return "FLOAT"
    if isinstance(t, DateTime):
        return "TIMESTAMP"
    if isinstance(t, JSON):
        return "JSON"
    if isinstance(t, String):
        return "VARCHAR"
    return str(t).upper()


def colunas(tabela):
    indexadas = {c for i in tabela.indexes for c in i.columns.keys()}
    for c in tabela.columns:
        if c.primary_key:
            marca = "PK"
        elif c.index or c.name in indexadas:
            marca = "IDX"
        else:
            marca = ""
        yield c.name, tipo_sql(c), marca


def altura(tabela) -> int:
    return ALT_CAB + len(tabela.columns) * ALT_LINHA + 22


def desenhar_tabela(tabela, x, y) -> str:
    h = altura(tabela)
    w = LARG_TABELA
    s = [
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="white" '
        f'stroke="black" stroke-width="4"/>',
        f'<path d="M{x},{y + ALT_CAB} V{y + 12} Q{x},{y} {x + 12},{y} '
        f'H{x + w - 12} Q{x + w},{y} {x + w},{y + 12} V{y + ALT_CAB} Z" '
        f'fill="#dcdcdc" stroke="black" stroke-width="4"/>',
        f'<text x="{x + w / 2}" y="{y + 56}" text-anchor="middle" '
        f'font-size="40" font-weight="bold">{escape(tabela.name)}</text>',
    ]
    yy = y + ALT_CAB + 38
    for i, (nome, tipo, marca) in enumerate(colunas(tabela)):
        pk = marca == "PK"
        if marca:
            s.append(f'<text x="{x + 18}" y="{yy - 3}" font-size="24" '
                     f'font-weight="bold">{marca}</text>')
        peso = ' font-weight="bold"' if pk else ""
        s.append(f'<text x="{x + 108}" y="{yy}" font-size="31"{peso}>{escape(nome)}</text>')
        s.append(f'<text x="{x + w - 18}" y="{yy}" text-anchor="end" font-size="29" '
                 f'font-style="italic">{tipo}</text>')
        if pk:
            s.append(f'<line x1="{x}" y1="{yy + 15}" x2="{x + w}" y2="{yy + 15}" '
                     f'stroke="black" stroke-width="2"/>')
        yy += ALT_LINHA
    return "\n".join(s)


def main(saida: str) -> None:
    t = SQLModel.metadata.tables
    sug, bdc, chunk = t["suggestion"], t["bugdetectioncase"], t["codechunk"]

    x_esq, x_dir = MARGEM, MARGEM + LARG_TABELA + 60
    y_topo = MARGEM
    base_topo = y_topo + max(altura(sug), altura(bdc))
    x_meio = (x_esq + x_dir + LARG_TABELA) / 2 - LARG_TABELA / 2
    y_chunk = base_topo + 140
    largura = x_dir + LARG_TABELA + MARGEM
    y_legenda = y_chunk + altura(chunk) + 110
    altura_total = y_legenda + 110

    # Ligações lógicas (tracejadas): saem da base de cada tabela de análise e
    # chegam à lateral de codechunk, na altura da linha de "repo".
    y_lig = y_chunk + ALT_CAB + ALT_LINHA * 2 - 10
    x_sug = x_esq + 200
    x_bdc = x_dir + LARG_TABELA - 200
    tr = 'stroke="black" stroke-width="4" stroke-dasharray="16,10" fill="none"'
    ligacoes = [
        f'<path d="M{x_sug},{y_topo + altura(sug)} V{y_lig} H{x_meio - 6}" {tr}/>',
        f'<path d="M{x_bdc},{y_topo + altura(bdc)} V{y_lig} H{x_meio + LARG_TABELA + 6}" {tr}/>',
        f'<text x="{x_sug + 18}" y="{y_topo + altura(sug) + 38}" font-size="31" font-weight="bold">N</text>',
        f'<text x="{x_meio - 40}" y="{y_lig - 15}" font-size="31" font-weight="bold">N</text>',
        f'<text x="{x_bdc - 42}" y="{y_topo + altura(bdc) + 38}" font-size="31" font-weight="bold">N</text>',
        f'<text x="{x_meio + LARG_TABELA + 12}" y="{y_lig - 15}" font-size="31" font-weight="bold">N</text>',
    ]
    for cx in ((x_sug + x_meio) / 2 - 10, (x_bdc + x_meio + LARG_TABELA) / 2 + 10):
        ligacoes.append(
            f'<text x="{cx}" y="{y_lig + 48}" text-anchor="middle" font-size="29">mesmo repositório</text>'
            f'<text x="{cx}" y="{y_lig + 84}" text-anchor="middle" font-size="29">(owner, repo)</text>'
        )

    legenda = (
        f'<text x="{largura / 2}" y="{y_legenda}" text-anchor="middle" font-size="27">'
        "PK = chave primária · IDX = campo indexado · linha tracejada = associação "
        "lógica por valor, sem chave estrangeira</text>"
        f'<text x="{largura / 2}" y="{y_legenda + 70}" text-anchor="middle" font-size="27" '
        'font-style="italic">Banco PostgreSQL (Supabase) em produção; SQLite no ambiente local</text>'
    )

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{largura}" height="{altura_total}" '
        f'font-family="{FONTE}">\n<rect width="100%" height="100%" fill="white"/>\n'
        + "\n".join(ligacoes) + "\n"
        + desenhar_tabela(sug, x_esq, y_topo) + "\n"
        + desenhar_tabela(bdc, x_dir, y_topo) + "\n"
        + desenhar_tabela(chunk, x_meio, y_chunk) + "\n"
        + legenda + "\n</svg>\n"
    )
    with open(saida, "w", encoding="utf-8") as f:
        f.write(svg)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "modelo_er.svg")
