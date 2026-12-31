# Painel de lavandarias Speed Queen

Recolhe de 10 em 10 minutos o estado das máquinas de cada loja, conta as lavagens e
secagens concluídas por dia e mostra tudo num painel. Corre de graça no GitHub
(Actions + Pages), sem base de dados externa.

## Ficheiros

| Ficheiro | Para quê |
|---|---|
| `stores.csv` | As lojas: nome, cidade, PIN. Para juntar uma loja, acrescenta uma linha. |
| `collector.py` | A recolha. Só usa o Python que já vem no GitHub, não há nada para instalar. |
| `.github/workflows/recolha.yml` | Manda o GitHub correr o collector de 10 em 10 minutos. |
| `index.html` | O painel (GitHub Pages). |
| `data/` | Criada pela recolha: `latest.json` (estado atual), `resumo_diario*.csv` (o que o painel lê) e `ciclos-AAAA-MM*.csv` (um registo por ciclo). |

## Pôr a funcionar

1. Repositório **público** no GitHub com estes ficheiros (a pasta `.github` inclusive).
2. Settings → Pages → "Deploy from a branch" → `main` / `(root)`. O painel fica em `https://TEU-UTILIZADOR.github.io/NOME-DO-REPOSITORIO/`.
3. Separador Actions → Recolha → Run workflow, para testar à mão. Depois repete-se sozinho.

## Fonte de dados

Está em **modo simulado** (`FONTE = "simulada"` no `collector.py`): os números são inventados, mas coerentes
entre leituras, e o painel avisa disso. Os ficheiros simulados têm `_simulado` no nome e não se misturam com os reais.
Para ligar à app: implementar `fetch_location_status()` com o pedido real e mudar `FONTE` para `"speedqueen"`.

## Notas

- Repositório público significa que as contagens por loja ficam legíveis por quem tiver o link. Não há dados pessoais.
- Como se lê de 10 em 10 minutos, início e fim de cada ciclo têm uma margem de cerca de 10 minutos, e um ciclo mais curto do que isso pode escapar.
- O GitHub pode atrasar as execuções agendadas alguns minutos em horas de pico.
- Resumo no terminal: `python3 collector.py --resumo 2026-12`.


## Receita estimada e prolongamentos

- `precos.csv` guarda o preço de cada tipo de máquina por loja. Secadoras: preço do bloco base e minutos do bloco
  (ex. Algoz 3 € / 18 min). Lavadoras: preço fixo por ciclo (acrescenta uma linha por modelo, ex. SY80U).
- A recolha lê os minutos que faltam em cada máquina. Se subirem, o cliente acrescentou tempo: soma-se aos
  minutos pagos. A receita de uma secadora = minutos pagos × preço por minuto.
- Ciclos sem preço em `precos.csv` aparecem como "Ciclos sem preço" e não entram na receita.


## Como se conta (atualizado)

- O pagamento conta-se **no arranque** da máquina, não quando acaba. Lavadora: preço fixo do modelo. Secadora: minutos que mostra ao arrancar, arredondados para cima ao bloco pago (por exemplo 10 ou 16 min) e multiplicados pelo preço do bloco.
- Os minutos que faltam nunca sobem sozinhos. Se subirem entre duas leituras e o ciclo anterior já teria acabado, é um cliente novo (conta outro arranque, mesmo que a máquina nunca tenha aparecido livre). Se ainda tinha tempo, numa secadora é tempo acrescentado e soma só a receita desses minutos.
- `data/ciclos-AAAA-MM.csv` tem uma linha por pagamento (`evento` = `inicio` ou `acrescimo`).

## Receita por tipo e quanto tempo se guardam os dados

- `resumo_diario.csv` tem, por dia e loja, a receita total e a divisão `receita_lav_eur` (lavagens) e `receita_sec_eur` (secagens).
- Nada é apagado automaticamente: o GitHub guarda todos os ficheiros e todo o histórico das alterações enquanto o repositório existir. Crescem pouco: `resumo_diario.csv` ~ algumas dezenas de KB por ano e `ciclos-AAAA-MM.csv` ~ 100 KB por mês; o que mais pesa é o histórico das leituras (`latest.json` a cada 10 min), na ordem de 100 a 200 MB por ano.

## Máquinas para animais (Frontload)
Loulé W250 e Residence W5 são máquinas para animais. Mantêm-se sempre na recolha (ciclos, receita e ocupação) para
permitir avaliar mais tarde se compensa ter uma. Não apagar nem filtrar estes dados. Preço atual: 4,00 € por ciclo.
