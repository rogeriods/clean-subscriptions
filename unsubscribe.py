#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Cancela TODAS as inscrições do canal logado em https://www.youtube.com/feed/channels

Fluxo executado no navegador real (Chrome já logado na sua conta):

    1. conecta ao Chrome via CDP (porta de depuração) -> mantém a sessão/login;
    2. abre (ou reutiliza) a aba https://www.youtube.com/feed/channels;
    3. rola a página até carregar todos os canais (carregamento infinito);
    4. em loop:
         - acha o próximo canal com botão "Inscrito";
         - clica em "Inscrito";
         - aguarda o modal "Cancelar inscrição no canal <nome>?";
         - clica em "Cancelar inscrição";
         - confirma que o botão deixou de estar "Inscrito" antes de contar sucesso;
    5. ao final, mostra o resumo e grava um log.

O script é resiliente a mudanças do YouTube: ele localiza os botões pelo texto
("Inscrito"/"Subscribed"), não por seletores frágeis de classe.

Uso (Windows PowerShell):

    # 1) instalar a biblioteca
    pip install playwright

    # 2) fechar o Chrome e abrir com depuração remota
    & "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" `
        --remote-debugging-port=9222 `
        --user-data-dir="$env:TEMP\chrome-yt"

    # 3) no Chrome que abriu, faça login no YouTube e deixe aberto

    # 4) testar sem cancelar nada
    python unsubscribe.py --dry-run

    # 5) cancelar de verdade
    python unsubscribe.py

Opções úteis:
    --limit 50            cancela no máximo 50 canais nesta execução
    --delay-min 1.5       intervalo mínimo entre canais (segundos)
    --delay-max 4         intervalo máximo entre canais (segundos)
    --pause-every 25      pausa longa a cada N cancelamentos
    --pause-seconds 10    duração da pausa longa
    --profile CAMINHO     alternativa ao CDP: abre um Chrome persistente próprio
    --url URL             outra URL de origem (padrão: /feed/channels)
    --log ARQUIVO         onde gravar o log (padrão: unsubscribe.log)
    --debug               imprime o HTML/aria do card quando um canal falhar
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://www.youtube.com/feed/channels"

# ---------------------------------------------------------------------------
# JavaScript compartilhado
#
# Tudo roda no contexto da página. As funções abaixo são injetadas dentro de
# cada avaliação para não depender de estado global entre navegações.
# ---------------------------------------------------------------------------

HELPERS = r"""
const __csVisible = (el) => {
  if (!el) return false;
  const style = getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
};

const __csSelector =
  '#subscribe-button button, ytd-subscribe-button-renderer button, yt-subscribe-button-view-model button';

// O botão de inscrição pode ser:
//   - "Inscrito" simples; ou
//   - um botão combinado "sino + Inscrito + seta", cujo aria-label fala de
//     notificações. Por isso o texto visível manda mais que o aria-label.
// NUNCA usar aria-pressed: o sino também tem aria-pressed="true".
const __csIsSubscribed = (btn) => {
  if (!btn) return false;

  const text = (btn.innerText || btn.textContent || '')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
  const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();

  // "Inscrever-se" (não inscrito) nunca deve ser tratado como inscrito.
  if (text.includes('inscrever')) return false;
  // O texto pode vir com ícones/emoji antes ou depois do rótulo.
  if (/\b(inscrito|inscrita|subscribed)\b/.test(text)) return true;
  // Botão só de ícone (sem texto) cujo aria descreve o cancelamento.
  if (/cancelar inscri|^unsubscribe\b/.test(aria)) return true;
  return false;
};

const __csButtons = () => Array.from(document.querySelectorAll(__csSelector));

const __csCard = (btn) =>
  btn.closest('ytd-grid-channel-renderer, ytd-channel-renderer, ytd-rich-item-renderer');

const __csCardButtons = (card) => {
  if (!card) return [];
  if (card.tagName === 'BUTTON') return [card];
  return Array.from(card.querySelectorAll(__csSelector));
};

// Estado do card: 'subscribed', 'unsubscribed' ou 'gone'.
const __csState = (card) => {
  const visible = __csCardButtons(card).filter(__csVisible);
  if (!visible.length) return 'gone';
  if (visible.some(__csIsSubscribed)) return 'subscribed';
  return 'unsubscribed';
};

const __csName = (card, btn) => {
  if (card) {
    const direct = [
      '#channel-title',
      'ytd-channel-name #text',
      '#channel-name #text',
      '#channel-name',
      'a#main-link',
      'yt-formatted-string#text',
    ];
    for (const sel of direct) {
      const el = card.querySelector(sel);
      const value = el ? (el.innerText || el.textContent || '').trim() : '';
      const first = value
        .split('\n')
        .map((part) => part.trim())
        .find(Boolean);
      if (first && !/^(inscrito|inscrever-se|subscribed)$/i.test(first)) return first;
    }
  }

  // Fallback confiável: "Cancelar inscrição no canal X?" /
  // "...notificação para o canal X." / "Unsubscribe from X"
  const aria = (btn.getAttribute('aria-label') || '').trim();
  const match = aria.match(
    /(?:no canal|para o canal|from channel|canal|channel)\s+(.+?)(?:[.?!]|$)/i
  );
  if (match && match[1].trim()) return match[1].trim();

  if (card) {
    const link = card.querySelector(
      'a[href^="/@"], a[href^="/channel/"], a[href^="/c/"], a[href^="/user/"]'
    );
    const linkName = link ? (link.innerText || link.textContent || '').trim().split('\n')[0] : '';
    if (linkName) return linkName;
  }
  return aria || '(canal sem nome)';
};

const __csDialogs = () =>
  Array.from(
    document.querySelectorAll(
      'yt-confirm-dialog-renderer, ytd-confirm-dialog-renderer, ytd-menu-popup-renderer, ' +
        'ytd-modal-with-title-and-button-renderer, tp-yt-paper-dialog, tp-yt-iron-dropdown'
    )
  ).filter((el) => __csVisible(el) && /cancelar inscri|unsubscribe/i.test(el.innerText || ''));
"""
# Nota: o texto do modal é "Cancelar inscrição no canal X?" -> casa com o regex.


def js(body: str) -> str:
    """Monta uma função JS que já contém os helpers."""
    return "() => {\n" + HELPERS + "\n" + body + "\n}"


JS_SCROLL = js(
    r"""
  window.scrollTo(0, document.documentElement.scrollHeight);
  return {
    height: document.documentElement.scrollHeight,
    count: __csButtons().length,
  };
"""
)

JS_MARK_NEXT = js(
    r"""
  document
    .querySelectorAll('[data-cs-target], [data-cs-card]')
    .forEach((el) => {
      el.removeAttribute('data-cs-target');
      el.removeAttribute('data-cs-card');
    });

  for (const btn of __csButtons()) {
    if (!__csVisible(btn)) continue;
    if (!__csIsSubscribed(btn)) continue;

    const card = __csCard(btn) || btn;
    if (card.hasAttribute('data-cs-skip')) continue;

    btn.setAttribute('data-cs-target', '1');
    card.setAttribute('data-cs-card', '1');
    return { found: true, name: __csName(card, btn) };
  }
  return { found: false, name: null };
"""
)

JS_STATE = js(
    r"""
  const card = document.querySelector('[data-cs-card]');
  if (!card) return 'gone';
  return __csState(card);
"""
)

JS_COUNT_REMAINING = js(
    r"""
  return __csButtons().filter((b) => {
    if (!__csVisible(b) || !__csIsSubscribed(b)) return false;
    const card = __csCard(b) || b;
    return !card.hasAttribute('data-cs-skip');
  }).length;
"""
)

JS_DIALOG_OPEN = js(
    r"""
  return __csDialogs().length > 0;
"""
)

JS_NOTIF_MENU_OPEN = js(
    r"""
  const menus = Array.from(
    document.querySelectorAll(
      'ytd-menu-popup-renderer, tp-yt-iron-dropdown, tp-yt-paper-dialog, ytd-multi-page-menu-renderer'
    )
  );
  return menus.some((el) => __csVisible(el) && /notifica|notification/i.test(el.innerText || ''));
"""
)

JS_CLICK_LABEL = js(
    r"""
  const btn = document.querySelector('[data-cs-target]');
  if (!btn) return false;
  const leaves = Array.from(btn.querySelectorAll('*')).reverse();
  const label = leaves.find(
    (el) => el.children.length === 0 && /^(inscrito|inscrita|subscribed)$/i.test((el.innerText || '').trim())
  );
  if (!label) return false;
  label.click();
  return true;
"""
)

JS_MARK_CONFIRM = js(
    r"""
  document
    .querySelectorAll('[data-cs-confirm]')
    .forEach((el) => el.removeAttribute('data-cs-confirm'));

  for (const dlg of __csDialogs()) {
    const candidates = [];

    // Modal clássico: botão #confirm-button.
    const confirmButton = dlg.querySelector('#confirm-button button, #confirm-button tp-yt-paper-button');
    if (confirmButton) candidates.push(confirmButton);
    const confirmBox = dlg.querySelector('#confirm-button');
    if (confirmBox) candidates.push(confirmBox);

    // Menu de notificações: itens não são <button>.
    Array.from(
      dlg.querySelectorAll(
        'ytd-menu-service-item-renderer, tp-yt-paper-item, [role="menuitem"], button, tp-yt-paper-button'
      )
    )
      .filter((el) => /cancelar inscri|unsubscribe/i.test(el.innerText || ''))
      .forEach((el) => candidates.push(el));

    const btn = candidates.find(__csVisible);
    if (btn) {
      btn.setAttribute('data-cs-confirm', '1');
      return btn.closest('ytd-menu-service-item-renderer, tp-yt-paper-item') ? 'menu' : 'dialog';
    }
  }
  return null;
"""
)

JS_COLLECT = js(
    r"""
  const names = [];
  for (const btn of __csButtons()) {
    if (!__csVisible(btn)) continue;
    if (!__csIsSubscribed(btn)) continue;
    names.push(__csName(__csCard(btn) || btn, btn));
  }
  return names;
"""
)

JS_REMARK = js(
    r"""
  const card = document.querySelector('[data-cs-card]');
  if (!card) return false;
  const btn = __csCardButtons(card).find((b) => __csVisible(b) && __csIsSubscribed(b));
  if (!btn) return false;
  document
    .querySelectorAll('[data-cs-target]')
    .forEach((el) => el.removeAttribute('data-cs-target'));
  btn.setAttribute('data-cs-target', '1');
  return true;
"""
)

JS_SKIP_TARGET = js(
    r"""
  const card = document.querySelector('[data-cs-card]');
  document
    .querySelectorAll('[data-cs-target], [data-cs-card]')
    .forEach((el) => {
      el.removeAttribute('data-cs-target');
      el.removeAttribute('data-cs-card');
    });
  if (!card) return false;
  card.setAttribute('data-cs-skip', '1');
  return true;
"""
)

JS_DEBUG_TARGET = js(
    r"""
  const card = document.querySelector('[data-cs-card]');
  const btn = document.querySelector('[data-cs-target]');
  return {
    buttonText: btn ? (btn.innerText || '').trim().slice(0, 120) : null,
    buttonAria: btn ? (btn.getAttribute('aria-label') || '').slice(0, 200) : null,
    cardTag: card ? card.tagName : null,
    cardHtml: card ? card.outerHTML.replace(/\s+/g, ' ').slice(0, 900) : null,
    buttons: card
      ? Array.from(card.querySelectorAll('button')).map((b) => ({
          text: (b.innerText || '').trim().slice(0, 80),
          aria: (b.getAttribute('aria-label') || '').slice(0, 120),
          pressed: b.getAttribute('aria-pressed'),
        }))
      : [],
  };
"""
)

JS_LOGGED_IN = "() => !!document.querySelector('#avatar-btn, ytd-masthead #avatar-btn')"
# ---------------------------------------------------------------------------
# Helpers Python
# ---------------------------------------------------------------------------


def now() -> str:
    return datetime.now().strftime("%H:%M:%S")


class Reporter:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.ok = 0
        self.fail = 0

    def line(self, msg: str) -> None:
        text = f"[{now()}] {msg}"
        print(text)
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass

    def success(self, name: str) -> None:
        self.ok += 1
        self.line(f"OK   ({self.ok:3d}) cancelado: {name}")

    def error(self, name: str, reason: str) -> None:
        self.fail += 1
        self.line(f"ERRO ({self.fail:3d}) {name}: {reason}")


def wait_until_state(page: Any, wanted: set[str], timeout: float) -> str:
    deadline = time.monotonic() + timeout
    state = "subscribed"
    while time.monotonic() < deadline:
        state = page.evaluate(JS_STATE)
        if state in wanted:
            return state
        time.sleep(0.25)
    return state


def load_all_channels(page: Any, max_stable: int = 8, timeout: float = 180.0) -> int:
    """Rola até o fim para o carregamento infinito renderizar todos os canais."""
    start = time.monotonic()
    last: tuple[int, int] = (-1, -1)
    stable = 0

    while stable < max_stable and time.monotonic() - start < timeout:
        info = page.evaluate(JS_SCROLL)
        current = (int(info["height"]), int(info["count"]))
        if current == last:
            stable += 1
        else:
            stable = 0
            last = current
        time.sleep(0.7)

    return last[1]


def click_element(page: Any, selector: str, timeout: float = 5000) -> None:
    """Clique "de verdade" (Playwright) com fallback para el.click() via JS."""
    locator = page.locator(selector).first
    try:
        locator.click(timeout=timeout)
    except Exception:
        locator.evaluate("el => el.click()")


def close_stray_popup(page: Any) -> None:
    """Fecha qualquer modal/menu aberto (Escape + clique fora)."""
    try:
        page.keyboard.press("Escape")
        time.sleep(0.3)
        if page.evaluate(JS_DIALOG_OPEN):
            page.mouse.click(5, 5)
            time.sleep(0.3)
    except Exception:
        pass


def dismiss_cookie_banner(page: Any) -> None:
    """Aceita o banner de cookies se ele estiver bloqueando a página."""
    try:
        if page.locator(
            "ytd-consent-bump-v2-lightbox button, tp-yt-paper-dialog button"
        ).first.is_visible(timeout=1000):
            for label in ("Aceitar tudo", "Accept all", "Aceitar"):
                btn = page.get_by_role("button", name=label, exact=False)
                if btn.count():
                    btn.first.click(timeout=3000)
                    time.sleep(0.5)
                    return
    except Exception:
        pass


def get_page(context: Any) -> Any:
    """Reutiliza uma aba existente do YouTube ou abre uma nova."""
    candidates = [p for p in context.pages if "youtube.com" in (p.url or "")]
    page = candidates[0] if candidates else (context.pages[0] if context.pages else context.new_page())
    try:
        page.bring_to_front()
    except Exception:
        pass
    return page


def confirm_dialog(page: Any, timeout: float = 6.0) -> str | None:
    """Aguarda um alvo clicável ("Cancelar inscrição" no modal ou no menu) e clica.

    Retorna 'dialog' ou 'menu'; None se nada apareceu.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        kind = page.evaluate(JS_MARK_CONFIRM)
        if kind:
            try:
                click_element(page, '[data-cs-confirm="1"]')
            except Exception:
                return None
            page.evaluate(
                "() => document.querySelector('[data-cs-confirm]')?.removeAttribute('data-cs-confirm')"
            )
            return kind
        time.sleep(0.25)
    return None


def finish_unsubscribe(page: Any, timeout: float = 8.0) -> str:
    """Aguarda o card mudar de estado; confirma um segundo modal, se aparecer."""
    deadline = time.monotonic() + timeout
    state = "subscribed"
    while time.monotonic() < deadline:
        if page.evaluate(JS_DIALOG_OPEN):
            confirm_dialog(page, timeout=2.0)
        state = page.evaluate(JS_STATE)
        if state in {"gone", "unsubscribed"}:
            return state
        time.sleep(0.3)
    return state


def unsubscribe_one(page: Any) -> tuple[bool, str]:
    """Tenta cancelar a inscrição do canal marcado em JS_MARK_NEXT."""
    click_element(page, '[data-cs-target="1"]')

    # O clique abre um modal de confirmação ou um menu com o item
    # "Cancelar inscrição" (e às vezes o modal vem depois do item).
    kind = confirm_dialog(page, timeout=6.0)
    if kind:
        state = finish_unsubscribe(page, timeout=8.0)
        if state in {"gone", "unsubscribed"}:
            return True, "menu confirmado" if kind == "menu" else "modal confirmado"
    else:
        # O clique pode ter caído no sino/seta, abrindo o menu de notificações.
        if page.evaluate(JS_NOTIF_MENU_OPEN):
            close_stray_popup(page)
            if page.evaluate(JS_CLICK_LABEL) and confirm_dialog(page, timeout=5.0):
                state = finish_unsubscribe(page, timeout=8.0)
                if state in {"gone", "unsubscribed"}:
                    return True, "modal confirmado (rótulo)"

        # Pode ter cancelado direto (sem modal) ou o clique não registrou.
        state = wait_until_state(page, {"gone", "unsubscribed"}, timeout=4)
        if state in {"gone", "unsubscribed"}:
            return True, "sem modal"
        return False, "modal não abriu / clique sem efeito"

    # Última tentativa no MESMO canal: fecha o popup e clica em "Inscrito" de novo.
    close_stray_popup(page)
    if page.evaluate(JS_REMARK):
        try:
            click_element(page, '[data-cs-target="1"]')
        except Exception:
            return False, "botão sumiu durante a nova tentativa"
        if confirm_dialog(page, timeout=4.0):
            state = finish_unsubscribe(page, timeout=6.0)
            return state in {"gone", "unsubscribed"}, "retry"
    return False, "botão continuou como Inscrito"


def run(args: argparse.Namespace) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright não instalado. Rode: pip install playwright", file=sys.stderr)
        return 2

    reporter = Reporter(Path(args.log))
    started = time.monotonic()

    with sync_playwright() as p:
        if args.profile:
            print(f"Abrindo Chrome com perfil persistente em {args.profile!r}...")
            context = p.chromium.launch_persistent_context(
                str(Path(args.profile).expanduser()),
                channel="chrome",
                headless=False,
                no_viewport=True,
                args=["--start-maximized"],
            )
            browser = None
        else:
            try:
                browser = p.chromium.connect_over_cdp(args.cdp_url)
            except Exception as exc:  # noqa: BLE001
                print(
                    "Não consegui conectar ao Chrome.\n"
                    f"Detalhe: {exc}\n\n"
                    "Abra o Chrome com depuração remota, por exemplo:\n"
                    '  & "$env:ProgramFiles\\Google\\Chrome\\Application\\chrome.exe" '
                    '--remote-debugging-port=9222 --user-data-dir="$env:TEMP\\chrome-yt"\n'
                    "Depois faça login no YouTube nessa janela e rode o script de novo.",
                    file=sys.stderr,
                )
                return 2
            if not browser.contexts:
                print("Chrome conectado, mas sem contexto disponível.", file=sys.stderr)
                return 2
            context = browser.contexts[0]

        page = get_page(context)
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        dismiss_cookie_banner(page)

        try:
            page.wait_for_selector(
                "ytd-subscribe-button-renderer, yt-subscribe-button-view-model",
                timeout=20000,
            )
        except Exception:
            print(
                "Não encontrei a lista de inscrições.\n"
                "Verifique se você está logado no YouTube nesta janela.",
                file=sys.stderr,
            )
            return 3

        if not page.evaluate(JS_LOGGED_IN):
            print(
                "Parece que você não está logado no YouTube nessa janela do Chrome.",
                file=sys.stderr,
            )
            return 3

        print("Carregando todos os canais (rolagem automática)...")
        total = load_all_channels(page)
        remaining = page.evaluate(JS_COUNT_REMAINING)
        reporter.line(f"Canais carregados: {total} | com botão 'Inscrito': {remaining}")

        if remaining == 0:
            print("Nada para cancelar.")
            return 0

        if args.dry_run:
            names = page.evaluate(JS_COLLECT)
            shown = names[: args.limit] if args.limit > 0 else names
            for index, name in enumerate(shown, 1):
                reporter.line(f"DRY-RUN [{index:3d}] cancelaria: {name}")
            reporter.line(
                f"DRY-RUN: {len(shown)} canal(is) seriam cancelados — nenhum clique foi feito."
            )
            return 0

        limit = args.limit if args.limit > 0 else remaining
        processed = 0
        consecutive_failures = 0

        while processed < limit:
            target = page.evaluate(JS_MARK_NEXT)
            if not target["found"]:
                reporter.line("Nenhuma inscrição restante encontrada na página.")
                break

            name = target["name"] or "(canal sem nome)"

            ok, detail = unsubscribe_one(page)

            if ok:
                reporter.success(f"{name}  ({detail})")
                consecutive_failures = 0
                processed += 1
            else:
                reporter.error(name, detail)
                consecutive_failures += 1
                close_stray_popup(page)
                if args.debug:
                    info = page.evaluate(JS_DEBUG_TARGET)
                    reporter.line("DEBUG " + json.dumps(info, ensure_ascii=False))
                page.evaluate(JS_SKIP_TARGET)
                if consecutive_failures >= args.max_failures:
                    reporter.line(
                        f"{consecutive_failures} falhas seguidas — interrompendo por segurança."
                    )
                    break

            if args.pause_every and processed and processed % args.pause_every == 0:
                reporter.line(
                    f"Pausa de {args.pause_seconds}s após {processed} cancelamentos..."
                )
                time.sleep(args.pause_seconds)

            time.sleep(random.uniform(args.delay_min, args.delay_max))

        elapsed = time.monotonic() - started
        left = page.evaluate(JS_COUNT_REMAINING)
        skipped = page.evaluate("() => document.querySelectorAll('[data-cs-skip]').length")
        reporter.line(
            f"Resumo: {reporter.ok} cancelados, {reporter.fail} falhas "
            f"({skipped} canais ignorados), {left} ainda 'Inscrito' na página, "
            f"{elapsed:.0f}s. Log: {reporter.log_path}"
        )

        if browser is not None:
            reporter.line("Mantendo o Chrome aberto (a conexão CDP foi apenas encerrada).")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cancela todas as inscrições de https://www.youtube.com/feed/channels."
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="URL de origem (padrão: %(default)s)")
    parser.add_argument(
        "--cdp-url",
        default="http://127.0.0.1:9222",
        help="Endereço do Chrome com depuração remota (padrão: %(default)s)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="Abre um Chrome próprio e persistente neste diretório (alternativa ao CDP).",
    )
    parser.add_argument("--limit", type=int, default=0, help="Máximo de canais a cancelar (0 = todos)")
    parser.add_argument(
        "--dry-run", action="store_true", help="Só lista o que seria cancelado, sem clicar."
    )
    parser.add_argument("--delay-min", type=float, default=1.2, help="Espera mínima entre canais (s)")
    parser.add_argument("--delay-max", type=float, default=3.0, help="Espera máxima entre canais (s)")
    parser.add_argument("--pause-every", type=int, default=25, help="Pausa longa a cada N canais (0 desliga)")
    parser.add_argument("--pause-seconds", type=float, default=10.0, help="Duração da pausa longa (s)")
    parser.add_argument("--max-failures", type=int, default=5, help="Aborta após N falhas seguidas")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Em caso de falha, imprime o HTML/aria do card para diagnóstico.",
    )
    parser.add_argument("--log", default="unsubscribe.log", help="Arquivo de log")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.delay_max < args.delay_min:
        args.delay_max = args.delay_min
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
