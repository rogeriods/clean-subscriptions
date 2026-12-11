# Limpa Inscrições YouTUBE

Cancela inscrições em massa na página <https://www.youtube.com/feed/channels>
clicando em **Inscrito → Cancelar inscrição** (modal de confirmação) em cada canal.

> Use por sua conta e risco: automatizar o YouTube pode acionar verificações
> antiabuso (captcha, bloqueio temporário). O script tem pausas aleatórias e
> interrompe sozinho após várias falhas seguidas para reduzir esse risco.

---

## Opção 1 — Python (recomendado)

Controla o **seu Chrome já logado**, então a sessão, cookies e o login do Google
são reaproveitados — não é preciso passar senha para o script.

### 1. Instalar a dependência

```powershell
pip install -r requirements.txt
# ou: pip install playwright
```

Não precisa rodar `playwright install`: o script usa o Chrome instalado
(`channel="chrome"`).

### 2. Abrir o Chrome com depuração remota

Feche as janelas do Chrome e rode no PowerShell:

```powershell
& "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" `
    --remote-debugging-port=9222 `
    --user-data-dir="$env:TEMP\chrome-yt"
```

Na janela que abrir, entre no YouTube com a sua conta. Esse perfil fica salvo em
`%TEMP%\chrome-yt`, então o login persiste nas próximas execuções.

### 3. Testar sem cancelar nada

```powershell
python unsubscribe.py --dry-run
```

Isso lista os canais que seriam cancelados.

### 4. Cancelar de verdade

```powershell
python unsubscribe.py
```

### Opções

| Opção | Padrão | Descrição |
| --- | --- | --- |
| `--dry-run` | desligado | Só lista, não clica |
| `--limit N` | `0` (todos) | Cancela no máximo N canais nesta execução |
| `--delay-min` / `--delay-max` | `1.2` / `3.0` | Intervalo aleatório entre canais (segundos) |
| `--pause-every` / `--pause-seconds` | `25` / `10` | Pausa longa a cada N cancelamentos |
| `--max-failures` | `5` | Aborta após N falhas seguidas |
| `--debug` | desligado | Se um canal falhar, imprime o HTML/aria do card para diagnóstico |
| `--cdp-url` | `http://127.0.0.1:9222` | Endereço do Chrome com depuração |
| `--profile DIR` | — | Alternativa: abre um Chrome próprio e persistente |
| `--url` | `/feed/channels` | Página de origem |
| `--log` | `unsubscribe.log` | Arquivo de log |

### O que o script faz

1. Conecta no Chrome via CDP e abre a aba de inscrições.
2. Rola a página até o fim para carregar todos os canais (carregamento infinito).
3. Em loop: acha o próximo botão **Inscrito**, clica e confirma:
   - se abrir o modal *"Cancelar inscrição no canal \<nome\>?"*, clica em
     **Cancelar inscrição**;
   - se abrir o menu (Todas / Personalizadas / Nenhuma / **Cancelar inscrição**),
     clica no item *Cancelar inscrição* e, se um modal aparecer depois, confirma
     também.
4. Confirma que o botão virou **Inscrever-se** antes de contar como sucesso.
5. Canais que não respondem são **ignorados** (aparecem no resumo) para o
   processo não travar no mesmo card.
6. Grava o progresso em `unsubscribe.log` e mostra o resumo no final.

O script encontra os botões pelo **texto visível** ("Inscrito"/"Subscribed"), não
por classes CSS nem por `aria-pressed` — o sino de notificações também é um
`<button>` com `aria-pressed` e já causou cliques errados. Quando o botão é o
combinado *"sino + Inscrito + seta"* e o clique abre o menu (Todas /
Personalizadas / Nenhuma / **Cancelar inscrição**), o script clica no item
**Cancelar inscrição**. Modais escondidos no DOM são ignorados.

---

## Opção 2 — Console do navegador (`code.js`)

Sem instalar nada, mas sem as pausas/limites do script Python:

1. Abra <https://www.youtube.com/feed/channels>.
2. `F12` → aba **Console**.
3. Se o navegador bloquear a colagem, digite `allow pasting` e pressione Enter.
4. Cole o conteúdo de [`code.js`](code.js) e pressione Enter.

O `code.js` também rola a página para carregar todos os canais e trata o modal de
confirmação.

---

## Problemas comuns

- **"Não consegui conectar ao Chrome"**: o Chrome não foi aberto com
  `--remote-debugging-port=9222`, ou já havia um Chrome aberto usando o mesmo
  perfil. Feche todas as janelas e abra de novo com o comando acima.
- **"Parece que você não está logado"**: faça login na janela aberta com o
  `--user-data-dir` indicado.
- **A interface está em outro idioma**: o script entende português e inglês.
  Para espanhol, acrescente as palavras equivalentes nos regex do arquivo.
- **Muitos erros seguidos**: o YouTube pode estar pedindo verificação. Resolva no
  navegador e rode novamente com `--limit` menor.
