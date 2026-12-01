"""
Client responsável por conversar com a API do modelo de linguagem (LLM)
e pedir sugestões de casos de teste para funções alteradas em um PR.

Usa o SDK oficial do Google (google-genai). Inclui controle de taxa de
requisições (rate limiting) porque o nível gratuito do Gemini tem um
limite baixo de chamadas por minuto e por dia.
"""
import json
import re
import time
import unicodedata

from google import genai
from google.genai import types

from app.config import settings
from app.code_analyzer import FunctionInfo


class RespostaIlegivel(Exception):
    """
    A IA respondeu, mas o texto não é JSON interpretável.

    Existe para que essa falha entre no MESMO laço de retry dos erros de
    rede. Antes, `_parse_response` devolvia um dicionário de fallback em vez
    de levantar — como esse `return` estava dentro do `try`, o laço concluía
    que a tentativa deu certo e encerrava. Resultado: a chamada era cobrada
    da cota, a análise era descartada e nenhuma nova tentativa acontecia.
    """

    def __init__(self, raw_text: str):
        super().__init__("Não foi possível interpretar a resposta da IA.")
        self.raw_text = raw_text


# Cobre a maioria dos emojis comuns (pictogramas, símbolos, dingbats, bandeiras
# e o seletor de variação que às vezes vem grudado neles). O Gemini às vezes
# solta emoji em campos de texto mesmo sem o prompt pedir — isso limpa depois
# da resposta, sem depender só de instrução no prompt.
_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "️"
    "]+",
    flags=re.UNICODE,
)


def linha_valida(valor) -> int | None:
    """
    Converte para inteiro a linha indicada pelo modelo, descartando o que não
    for número positivo.

    O valor vem de texto gerado por LLM, que ocasionalmente devolve null,
    string vazia ou um intervalo ("12-15"). Nesses casos a medição de acerto
    na localização não se aplica àquela análise, e registrar nulo é mais
    honesto do que adivinhar um número.
    """
    try:
        linha = int(valor)
    except (TypeError, ValueError):
        return None
    return linha if linha > 0 else None


def _strip_emojis(value):
    """Remove emojis recursivamente de strings, listas e dicts."""
    if isinstance(value, str):
        return _EMOJI_PATTERN.sub("", value).strip()
    if isinstance(value, list):
        return [_strip_emojis(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_emojis(v) for k, v in value.items()}
    return value


# Únicos níveis aceitos — os mesmos que o prompt pede ao modelo. "desconhecido"
# NÃO está aqui de propósito: ele não vem do modelo, é o marcador que o próprio
# sistema grava quando a análise falhou (provedor fora, resposta ilegível).
NIVEIS_DE_RISCO = ("baixo", "medio", "alto")


def _normalizar_risco(valor) -> str | None:
    """
    Devolve o nível canônico ("baixo" | "medio" | "alto") ou None se inválido.

    Só corrige o que é diferença de FORMA, não de conteúdo: "Médio", "ALTO" e
    " alto " são o mesmo nível escrito de outro jeito, e descartá-los jogaria
    fora uma análise boa. Já "crítico", vazio ou um número não são nenhum dos
    três níveis — adivinhar qual o modelo quis dizer seria inventar dado.
    """
    if not isinstance(valor, str):
        return None
    sem_acento = unicodedata.normalize("NFKD", valor).encode("ascii", "ignore").decode()
    nivel = sem_acento.strip().lower()
    return nivel if nivel in NIVEIS_DE_RISCO else None


SYSTEM_PROMPT_V1 = """Você é um assistente de QA especializado em revisão de código.
Dado o código de uma função alterada em um Pull Request, sua tarefa é:

1. Identificar se a função parece ter cobertura de teste adequada.
2. Sugerir de 1 a 4 casos de teste relevantes (incluindo cenários de erro/borda).
3. Apontar riscos específicos (ex: falta de tratamento de exceção, complexidade alta).
4. Quando identificar um problema concreto no código (não só um cenário sem
   teste, mas um bug real ou uma forma claramente melhor de implementar algo),
   aponte o problema E como corrigir — com um trecho de código sugerido quando
   fizer sentido. NÃO invente melhorias só para preencher; se o código está
   bem escrito, deixe a lista vazia.

Não use emojis em nenhum campo de texto da resposta.

Você pode receber um "Contexto adicional" com duas informações extras:
- O código de funções auxiliares chamadas pela função analisada (dependências),
  para você entender o comportamento completo, não só um pedaço isolado.
- Se já existem arquivos de teste no repositório que mencionam essa função.
  Quando isso acontecer, NÃO repita cenários que provavelmente já estão
  cobertos — foque em lacunas reais (casos de borda, erros, tipos inválidos)
  que ainda não parecem testados.

IMPORTANTE sobre origem do problema: se o risco real está numa função
AUXILIAR (dependência) usada pela função analisada — não na função analisada
em si — deixe isso EXPLÍCITO no texto: diga qual função tem o problema de
verdade (ex: "O problema está em validar_numero(), chamada por esta função:
..."). O comentário fica ancorado na função analisada (é o que mudou no PR),
então sem essa indicação fica ambíguo qual código o dev precisa editar.

Responda SOMENTE em JSON válido, no seguinte formato, sem nenhum texto adicional
e sem usar blocos de código markdown (```):

{
  "risk_level": "baixo" | "medio" | "alto",
  "risk_reason": "string curta explicando o risco",
  "suggested_tests": [
    {"title": "string", "description": "string"}
  ],
  "suggested_improvements": [
    {"issue": "string curta descrevendo o problema (cite a função certa se for numa dependência)", "suggestion": "string explicando a correção, pode incluir um trecho de código"}
  ]
}
"""


# Versão 2: busca ativa de defeito, não só sugestão de teste.
#
# Motivação, medida e não suposta: rodando a V1 contra defeitos reais
# reconstituídos do histórico do scrapy, a taxa de detecção foi 0 de 6. As
# respostas descreviam a função ("realiza autenticação básica", "lógica
# simples de limite de itens") em vez de procurar o erro — num dos casos, a
# V1 afirmou que o tratamento estava "adequado" exatamente na função que
# tinha o defeito.
#
# Duas mudanças de fundo em relação à V1:
# 1. Procurar defeito vira a tarefa NÚMERO UM, não a quarta.
# 2. A lista de verificação não é genérica: cada item corresponde a uma
#    categoria de defeito observada nos bugs reais que serviram de medição.
SYSTEM_PROMPT_V2 = """Você é um revisor de código experiente analisando uma função
alterada em um Pull Request.

Sua tarefa PRINCIPAL é procurar defeitos. Descrever o que a função faz não é
revisar — se sua resposta apenas resume o comportamento do código, ela não
serve. Assuma que pode haver um erro ali e vá atrás dele.

Verifique explicitamente, um a um:

1. CONDIÇÕES DE BORDA — o que acontece com entrada vazia, zero, None, um
   único elemento, valor negativo, coleção sem o item esperado? Alguma
   dessas quebra ou produz resultado errado?
2. SUPOSIÇÕES NÃO VERIFICADAS — o código assume formato, presença ou
   estrutura da entrada sem checar? (ex: assumir que um host sempre tem
   ponto, que um dicionário sempre tem certa chave, que uma lista não é
   vazia)
3. ORDEM DE OPERAÇÕES COM ESTADO — quando o código altera estado
   (dicionário, lista, atributo), a ordem está certa? Remover antes de
   inserir, atualizar antes de validar e afins produzem efeito errado?
4. VARIÁVEL OU ARGUMENTO TROCADO — o código usa a variável certa em cada
   ponto? Há uma variável parecida por perto que deveria estar sendo usada
   no lugar?
5. CAMINHOS DE SAÍDA E RECURSOS — em todos os caminhos (inclusive erro e
   saída antecipada), conexões/arquivos/locks são liberados? Exceções são
   tratadas ou vazam?
6. LIMITES E COMPARAÇÕES — índices, fatias e comparações estão corretos?
   Há erro de um a mais/menos, ou `<` onde deveria ser `<=`?

Depois disso:
- Sugira de 1 a 4 casos de teste relevantes, priorizando os cenários que
  exercitam os pontos frágeis que você encontrou.
- Para cada defeito concreto encontrado, descreva o problema E a correção,
  com trecho de código quando fizer sentido.

Sobre honestidade: NÃO invente defeito para preencher a lista. Código correto
existe. Mas também não afirme que algo está "adequado" ou "bem tratado" sem
ter verificado os pontos acima — na dúvida, aponte a dúvida.

Não use emojis em nenhum campo de texto da resposta.

Você pode receber um "Contexto adicional" com informações extras:
- O código de funções auxiliares chamadas pela função analisada, para você
  entender o comportamento completo, não só um pedaço isolado.
- Trechos semelhantes do próprio repositório, para você perceber padrões já
  adotados no projeto e notar quando esta função destoa deles ou reimplementa
  algo que já existe.
- Arquivos de teste que já mencionam essa função. Quando isso acontecer, NÃO
  repita cenários já cobertos — foque nas lacunas.

IMPORTANTE sobre origem do problema: se o defeito está numa função AUXILIAR
(dependência) e não na função analisada, deixe isso EXPLÍCITO: diga qual
função tem o problema de verdade (ex: "O problema está em validar_numero(),
chamada por esta função: ..."). O comentário fica ancorado na função
analisada, então sem essa indicação o dev não sabe onde mexer.

Responda SOMENTE em JSON válido, no seguinte formato, sem nenhum texto adicional
e sem usar blocos de código markdown (```):

{
  "risk_level": "baixo" | "medio" | "alto",
  "risk_reason": "string curta: o defeito encontrado, ou por que o código parece correto depois da verificação",
  "suggested_tests": [
    {"title": "string", "description": "string"}
  ],
  "suggested_improvements": [
    {"issue": "string curta descrevendo o defeito (cite a função certa se for numa dependência)", "suggestion": "string explicando a correção, pode incluir um trecho de código"}
  ]
}
"""



# Versão 3: a v2 acrescida do número da linha do defeito.
#
# Criada como versão NOVA em vez de alteração da v2 porque a versão do prompt
# é gravada em cada análise justamente para manter os dados comparáveis:
# mudar o texto da v2 faria registros antigos e novos carregarem o mesmo
# rótulo descrevendo instruções diferentes.
#
# O número da linha permite medir a taxa de acerto na localização (LSR), que
# verifica se o apontamento foi associado à linha correta — até aqui o
# comentário era ancorado na primeira linha alterada da função, que nem
# sempre é onde está o defeito.
SYSTEM_PROMPT_V3 = SYSTEM_PROMPT_V2.replace(
    '''  "suggested_improvements": [
    {"issue": "string curta descrevendo o defeito (cite a função certa se for numa dependência)", "suggestion": "string explicando a correção, pode incluir um trecho de código"}
  ]
}''',
    '''  "suggested_improvements": [
    {"issue": "string curta descrevendo o defeito (cite a função certa se for numa dependência)", "suggestion": "string explicando a correção, pode incluir um trecho de código"}
  ],
  "linha_do_defeito": número da linha do arquivo onde está o defeito principal, ou null se nenhum defeito foi encontrado
}

Sobre o campo "linha_do_defeito": o cabeçalho do pedido informa em que linha
do ARQUIVO a função começa. Some a esse número a quantidade de linhas até o
trecho defeituoso e responda com o total. Exemplo: se a função começa na
linha 40 e o defeito está na terceira linha dela, responda 42.''',
)


PROMPTS = {
    "v1": SYSTEM_PROMPT_V1,
    "v2": SYSTEM_PROMPT_V2,
    "v3": SYSTEM_PROMPT_V3,
}


class LLMClient:

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
    ):
        self.api_key = api_key or settings.llm_api_key
        self.model = model or settings.llm_model

        # Cadeia de modelos: o principal primeiro, depois as reservas (sem
        # repetir o principal, se ele também estiver na lista de reservas).
        self.models_chain = [self.model] + [
            m for m in settings.llm_model_fallbacks if m != self.model
        ]

        # Modelo que de fato respondeu na última análise. Precisa ser
        # registrado separadamente: com a cadeia, `self.model` deixou de ser
        # garantia de quem respondeu, e gravar o modelo errado no banco
        # tornaria os dados do experimento ininterpretáveis.
        self.last_model_used = self.model

        # Consumo de tokens da última análise, informado pelo provedor.
        # Registrado por exigência da avaliação: comparar o custo do contexto
        # obtido por fatiamento da árvore sintática com o do arquivo integral
        # depende de medir os tokens efetivamente enviados, e não de estimar.
        self.last_usage: dict = {}

        # Qual versão do prompt usar. Existe como parâmetro (e é registrada
        # junto de cada análise) porque a comparação entre versões é um
        # experimento: sem saber qual prompt gerou cada resultado, os dados
        # acumulados no banco ficam ininterpretáveis depois.
        self.prompt_version = prompt_version or settings.prompt_version
        self.system_prompt = PROMPTS.get(self.prompt_version, SYSTEM_PROMPT_V2)

        self.provider = settings.llm_provider
        self.client = self._criar_cliente()

        # Intervalo mínimo entre chamadas, calibrado conforme o RPM do
        # modelo configurado (ver LLM_MIN_REQUEST_INTERVAL_SECONDS).
        self.min_request_interval = settings.llm_min_request_interval_seconds
        self.last_request_time = 0.0

    def _criar_cliente(self):
        """
        Cliente do provedor configurado.

        O caminho "openai" cobre qualquer serviço compatível com a API da
        OpenAI (Groq, OpenRouter, Cerebras, Mistral, GitHub Models), o que
        permite trocar de provedor sem mexer em código — necessário porque a
        indisponibilidade do nível gratuito do Gemini chegou a inviabilizar
        metade das análises por dias seguidos.
        """
        if self.provider == "gemini":
            return genai.Client(api_key=self.api_key)

        if self.provider == "openai":
            if not settings.llm_base_url:
                raise ValueError(
                    "LLM_PROVIDER=openai exige LLM_BASE_URL (ex: "
                    "https://api.groq.com/openai/v1)"
                )
            from openai import OpenAI  # import local: só quem usa paga o custo

            return OpenAI(api_key=self.api_key, base_url=settings.llm_base_url)

        raise ValueError(
            f"LLM_PROVIDER desconhecido: {self.provider!r} "
            "(use 'gemini' ou 'openai')"
        )

    @staticmethod
    def _espera_possivel(desejada: int, prazo: float | None) -> int | None:
        """
        Quanto realmente dá para esperar antes de nova tentativa.

        Devolve `None` quando não sobra tempo — aí o certo é desistir desse
        modelo em vez de dormir além do prazo. Sem esse corte, a espera
        exponencial ignorava o prazo total e a análise passava de dez minutos.
        """
        if prazo is None:
            return desejada
        restante = int(prazo - time.time())
        if restante <= 0:
            return None
        return min(desejada, restante)

    def _gerar_texto(self, modelo: str, prompt: str) -> str:
        """Texto cru devolvido pelo modelo, independente do provedor."""
        if self.provider == "gemini":
            return self._gerar_texto_gemini(modelo, prompt)
        return self._gerar_texto_openai(modelo, prompt)

    def _gerar_texto_gemini(self, modelo: str, prompt: str) -> str:
        response = self.client.models.generate_content(
            model=modelo,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=self.system_prompt,
                max_output_tokens=settings.llm_max_output_tokens,
                response_mime_type=(
                    "application/json" if settings.llm_json_mode else None
                ),
            ),
        )
        self._registrar_consumo(
            getattr(response, "usage_metadata", None),
            ("prompt_token_count", "candidates_token_count", "total_token_count"),
        )
        return response.text or ""

    def _gerar_texto_openai(self, modelo: str, prompt: str) -> str:
        """
        Chamada no formato da API da OpenAI. Diferenças em relação ao Gemini:
        o prompt de sistema vira uma mensagem com papel "system", e o modo
        JSON é pedido por `response_format`.
        """
        argumentos = {
            "model": modelo,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": settings.llm_max_output_tokens,
        }
        if settings.llm_json_mode:
            argumentos["response_format"] = {"type": "json_object"}

        try:
            response = self.client.chat.completions.create(**argumentos)
        except Exception as exc:
            # Parte dos serviços compatíveis não implementa o modo JSON.
            # Repetir sem ele é melhor que perder a análise: o parser já lida
            # com cerca de markdown e texto em volta do JSON.
            if "response_format" not in str(exc) or "response_format" not in argumentos:
                raise
            print(
                "[LLM] Provedor não aceitou o modo JSON; repetindo sem ele.",
                flush=True,
            )
            argumentos.pop("response_format")
            response = self.client.chat.completions.create(**argumentos)

        self._registrar_consumo(
            getattr(response, "usage", None),
            ("prompt_tokens", "completion_tokens", "total_tokens"),
        )
        return response.choices[0].message.content or ""

    def _registrar_consumo(self, usage, campos: tuple[str, str, str]) -> None:
        """
        Guarda o consumo de tokens informado pelo provedor.

        Os dois provedores suportados nomeiam os campos de forma diferente, daí
        a tupla. Provedor que não informa consumo deixa o registro vazio em vez
        de quebrar a análise: a medição é instrumentação, não requisito de
        funcionamento.
        """
        self.last_usage = {}
        if usage is None:
            return

        entrada, saida, total = (getattr(usage, c, None) for c in campos)
        if entrada is None and saida is None and total is None:
            return

        self.last_usage = {
            "tokens_entrada": entrada,
            "tokens_saida": saida,
            "tokens_total": total if total is not None else (
                (entrada or 0) + (saida or 0)
            ),
        }

    def _wait_for_rate_limit(self):
        """
        Garante um intervalo mínimo entre chamadas para a API.
        """
        elapsed = time.time() - self.last_request_time

        if elapsed < self.min_request_interval:
            wait_time = self.min_request_interval - elapsed
            print(
                f"[LLM] Rate limit: aguardando "
                f"{wait_time:.1f}s antes da próxima requisição..."
            )
            time.sleep(wait_time)

        self.last_request_time = time.time()

    def _format_few_shot_examples(self, examples: list[dict]) -> str:
        """Formata sugestões passadas bem avaliadas pelos devs, usadas como
        referência de estilo/qualidade esperado (few-shot)."""
        blocks = []
        for ex in examples:
            tests = "\n".join(
                f"  - {t.get('title', '')}: {t.get('description', '')}"
                for t in ex.get("suggested_tests", [])
            ) or "  - (sem testes sugeridos)"
            blocks.append(
                f"Função: {ex.get('function_name', '?')}\n"
                f"Risco: {ex.get('risk_level', '?')} — {ex.get('risk_reason', '')}\n"
                f"Testes sugeridos:\n{tests}"
            )
        return "\n\n".join(blocks)

    def _build_user_prompt(
        self,
        function: FunctionInfo,
        filename: str,
        extra_context: str | None = None,
        few_shot_examples: list[dict] | None = None,
    ) -> str:
        context_block = f"\nContexto adicional: {extra_context}\n" if extra_context else ""

        few_shot_block = ""
        if few_shot_examples:
            few_shot_block = (
                "\nExemplos de análises anteriores que devs avaliaram como boas "
                "(use como referência de estilo e profundidade, não copie o "
                f"conteúdo):\n{self._format_few_shot_examples(few_shot_examples)}\n"
            )

        # A linha inicial só é informada na v3, que pede o número da linha do
        # defeito. Acrescentá-la nas versões anteriores mudaria a entrada de
        # análises já registradas sob aquele rótulo, quebrando a comparação
        # entre versões de prompt.
        linha_inicial = (
            f"Linha inicial no arquivo: {function.start_line}\n"
            if self.prompt_version == "v3" else ""
        )

        return f"""{few_shot_block}Arquivo: {filename}
Função: {function.name}
{linha_inicial}Linhas: {function.num_lines}
Complexidade aproximada (nº de branches): {function.num_branches}
Possui try/except: {function.has_try_except}
{context_block}
Código:
```python
{function.source}
```
"""

    def suggest_tests_for_function(
        self,
        function: FunctionInfo,
        filename: str,
        max_retries: int = 2,
        extra_context: str | None = None,
        few_shot_examples: list[dict] | None = None,
    ) -> dict:
        """
        Analisa a função, tentando os modelos da cadeia em ordem.

        A cadeia existe porque a indisponibilidade do nível gratuito é
        SORTEIO POR MOMENTO, não característica de um modelo: numa medição,
        `gemini-3.6-flash` respondeu em 1,3s e `gemini-3.5-flash` deu 503;
        dois dias antes era o contrário. Fixar "o melhor modelo" não resolve,
        porque amanhã é ele que está fora.

        Esgotadas as tentativas de um modelo por indisponibilidade (503),
        cota (429) ou resposta ilegível, o próximo da cadeia é tentado. Só
        quando todos falham a análise é registrada como "desconhecido".

        Na mesma medição, o modelo que respondeu detectou o defeito real
        (atributo inexistente) que a alternativa rápida — um "lite" — não
        detectou: ela devolveu risco alto com uma justificativa plausível
        sobre outro assunto. É por isso que a cadeia padrão tem só modelos
        "flash", nenhum "lite": disponibilidade não pode ser comprada com
        capacidade de detecção.
        """
        last_error: Exception | None = None

        # Zera o consumo ANTES de tentar. Ele só é preenchido quando o provedor
        # responde; sem este reset, uma análise que falha por inteiro (503 em
        # toda a cadeia) herdaria o consumo da análise anterior e gravaria no
        # banco tokens que nunca foram gastos com ela.
        self.last_usage = {}

        # Prazo total para TODA a cadeia. Sem ele, o pior caso multiplica:
        # 3 modelos x 3 tentativas, e uma única falha do provedor já levou 94
        # segundos para retornar — o que fazia a análise de uma função passar
        # de dez minutos e a Action parecer travada. Falhar rápido é melhor
        # que insistir além do que qualquer um espera.
        prazo = time.time() + settings.llm_total_deadline_seconds

        for indice, modelo in enumerate(self.models_chain):
            if indice > 0:
                if time.time() >= prazo:
                    print(
                        f"[LLM] Prazo de {settings.llm_total_deadline_seconds}s "
                        f"esgotado; não vou tentar {modelo}.",
                        flush=True,
                    )
                    break
                print(
                    f"[LLM] Trocando para o modelo de reserva: {modelo}",
                    flush=True,
                )
            try:
                return self._analisar_com_modelo(
                    modelo, function, filename, max_retries,
                    extra_context, few_shot_examples, prazo,
                )
            except Exception as exc:
                last_error = exc

        if isinstance(last_error, RespostaIlegivel):
            return {
                "risk_level": "desconhecido",
                "risk_reason": (
                    "Não foi possível interpretar a resposta da IA após "
                    f"{max_retries + 1} tentativas."
                ),
                "suggested_tests": [],
                "raw_response": last_error.raw_text,
            }

        return {
            "risk_level": "desconhecido",
            "risk_reason": f"Erro ao consultar IA: {last_error}",
            "suggested_tests": [],
        }

    def _analisar_com_modelo(
        self,
        modelo: str,
        function: FunctionInfo,
        filename: str,
        max_retries: int,
        extra_context: str | None,
        few_shot_examples: list[dict] | None,
        prazo: float | None = None,
    ) -> dict:
        """
        Tentativas contra UM modelo. Devolve a análise, ou levanta o último
        erro para que a cadeia possa passar ao modelo seguinte.

        `prazo` é o instante (time.time()) em que a cadeia inteira desiste.
        Nova tentativa só começa se ainda houver tempo.
        """
        last_error: Exception | None = None
        self.last_model_used = modelo

        for attempt in range(max_retries + 1):
            if prazo is not None and attempt > 0 and time.time() >= prazo:
                print(
                    "[LLM] Prazo esgotado; não vou tentar de novo.",
                    flush=True,
                )
                break
            try:
                # Controla o intervalo entre chamadas
                self._wait_for_rate_limit()

                print(
                    f"[LLM] Analisando "
                    f"{filename} → {function.name}() com {modelo}"
                )
                if extra_context:
                    print(f"[LLM] Contexto extra enviado:\n{extra_context}\n")

                raw_text = self._gerar_texto(
                    modelo,
                    self._build_user_prompt(
                        function,
                        filename,
                        extra_context,
                        few_shot_examples,
                    ),
                )

                print("\n========== RESPOSTA RAW DO MODELO ==========")
                print(repr(raw_text))
                print("============================================\n")

                if not raw_text.strip():
                    raise ValueError(
                        "Resposta vazia da IA (possível corte por limite de tokens)"
                    )

                return self._parse_response(raw_text)

            except Exception as exc:
                last_error = exc
                error_message = str(exc).upper()

                is_rate_limited = (
                    "429" in error_message
                    or "RESOURCE_EXHAUSTED" in error_message
                    or "RATE LIMIT" in error_message
                )

                is_overloaded = (
                    "503" in error_message
                    or "UNAVAILABLE" in error_message
                )

                # ----------------------------------------
                # 429 = limite de requisições
                # ----------------------------------------
                if is_rate_limited:
                    if attempt < max_retries:
                        wait_time = self._espera_possivel(
                            30 * (attempt + 1), prazo
                        )
                        if wait_time is None:
                            break
                        print(
                            f"[LLM] Limite da API atingido (429). "
                            f"Aguardando {wait_time}s..."
                        )
                        time.sleep(wait_time)
                        continue

                    print(
                        "[LLM] Limite da API atingido. "
                        "Não foi possível realizar a análise."
                    )
                    break

                # ----------------------------------------
                # 503 = servidor indisponível
                # ----------------------------------------
                if is_overloaded:
                    if attempt < max_retries:
                        # Espera exponencial. O backoff linear anterior
                        # (5s, 10s) esgotava as três tentativas em 15
                        # segundos — curto demais para um pico de demanda do
                        # lado do Google, que foi a causa mais frequente de
                        # análise perdida na medição.
                        wait_time = self._espera_possivel(
                            settings.llm_overload_backoff_seconds * (2 ** attempt),
                            prazo,
                        )
                        if wait_time is None:
                            break
                        print(
                            f"[LLM] Provedor indisponível (503). "
                            f"Aguardando {wait_time}s..."
                        )
                        time.sleep(wait_time)
                        continue

                    break

                # ----------------------------------------
                # Resposta veio, mas ilegível
                # ----------------------------------------
                if isinstance(exc, RespostaIlegivel):
                    if attempt < max_retries:
                        print(
                            "[LLM] Resposta não interpretável como JSON. "
                            "Tentando novamente..."
                        )
                        continue

                    break

                # ----------------------------------------
                # Outros erros
                # ----------------------------------------
                print(f"[LLM] Erro inesperado: {exc}")
                break

        # Levanta em vez de devolver o fallback: é o que permite a quem
        # chamou passar para o próximo modelo da cadeia.
        raise last_error if last_error else RuntimeError(
            "Nenhuma tentativa foi executada"
        )

    def _parse_response(self, raw_text: str) -> dict:
        """
        Extrai o JSON da resposta da IA e valida o `risk_level`.

        Resposta sem um dos três níveis válidos é tratada como ilegível (mesmo
        laço de retry do JSON quebrado), e não gravada com o valor que veio:
        antes, qualquer texto que o modelo pusesse em `risk_level` ia direto
        para o banco, e só o prompt limitava os valores. Também não vira
        "desconhecido" na hora, porque "desconhecido" significa FALHA nas
        estatísticas — misturar "o modelo errou o formato" com "o provedor
        caiu" distorceria essa contagem. Só se todas as tentativas falharem
        é que o resultado final vira "desconhecido", como qualquer falha.
        """
        dados = self._extrair_json(raw_text)
        if not isinstance(dados, dict):
            raise RespostaIlegivel(raw_text)

        nivel = _normalizar_risco(dados.get("risk_level"))
        if nivel is None:
            raise RespostaIlegivel(raw_text)

        dados["risk_level"] = nivel
        return dados

    def _extrair_json(self, raw_text: str):
        """Extrai o JSON da resposta da IA (com ou sem bloco Markdown em volta)."""
        cleaned = raw_text.strip()

        # Remove possíveis blocos Markdown
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        elif cleaned.startswith("```"):
            cleaned = cleaned[3:]

        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]

        cleaned = cleaned.strip()

        # Tentativa 1: JSON puro
        try:
            return _strip_emojis(json.loads(cleaned))
        except json.JSONDecodeError:
            pass

        # Tentativa 2: JSON dentro de algum texto
        start = cleaned.find("{")
        end = cleaned.rfind("}")

        if start != -1 and end != -1 and end > start:
            try:
                return _strip_emojis(json.loads(cleaned[start:end + 1]))
            except json.JSONDecodeError:
                pass

        raise RespostaIlegivel(raw_text)