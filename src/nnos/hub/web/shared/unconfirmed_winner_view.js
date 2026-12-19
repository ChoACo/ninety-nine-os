/**
 * Damine Unconfirmed Winner Review Session (PR-183)
 * - Visible ONLY to Admin & Damine tokens when pending items >= 1 (or opened directly)
 * - Candidate commenter selection -> @mention post -> auto band sync -> auto comment reopen
 * - 1-click manual '지금 댓글 오픈' button (Band permission -> 모든 멤버)
 */

import { escapeHtml, formatKrw } from "/shared/api.js?v=341";

export function createUnconfirmedWinnerView({
  container,
  client,
  showToast,
  onQueueChanged,
}) {
  let currentData = null;
  let busyId = "";
  let reopening = false;

  async function load({ force = false } = {}) {
    if (force) {
      client.invalidateCache("/api/stores/damine/band/winner-mention/review-queue");
    }
    try {
      const res = await client.apiFetch(
        "/api/stores/damine/band/winner-mention/review-queue",
        { cacheMs: force ? 0 : 3000 }
      );
      currentData = res;
      render();
      onQueueChanged?.(res);
      return res;
    } catch (err) {
      container.innerHTML = `
        <div class="card" style="padding:18px;text-align:center;color:var(--accent-rose);">
          미확인 낙찰자 목록을 불러오지 못했습니다: ${escapeHtml(err.message || String(err))}
        </div>
      `;
      return null;
    }
  }

  async function handleReopenComments() {
    if (reopening) return;
    if (!window.confirm("다미네 밴드 댓글을 지금 바로 '모든 멤버'로 오픈할까요?")) {
      return;
    }
    reopening = true;
    render();
    try {
      const res = await client.apiFetch("/api/stores/damine/band/permission", {
        method: "POST",
        body: JSON.stringify({ target_label: "모든 멤버" }),
      });
      if (res && res.ok !== false) {
        showToast?.("다미네 밴드 댓글을 '모든 멤버'로 오픈했습니다.", "ok");
      } else {
        showToast?.(res?.error || "댓글 오픈에 실패했습니다.", "error");
      }
      await load({ force: true });
    } catch (err) {
      showToast?.(`댓글 오픈 실패: ${err.message || err}`, "error");
    } finally {
      reopening = false;
      render();
    }
  }

  async function handleResolve(reviewId, action, nickname, priceKrw) {
    if (busyId) return;
    if (action === "post") {
      const cleanNick = String(nickname || "").trim().replace(/^@+/, "");
      const numPrice = Number(priceKrw || 0);
      if (!cleanNick || !Number.isFinite(numPrice) || numPrice <= 0) {
        showToast?.("낙찰자 닉네임과 낙찰 금액(원)을 입력해 주세요.", "error");
        return;
      }
      const token = numPrice >= 1000 && numPrice % 1000 === 0 ? numPrice / 1000 : numPrice;
      if (!window.confirm(`@${cleanNick} ${token} 댓글을 등록하고 확정할까요?`)) {
        return;
      }
    } else if (!window.confirm("이 게시글을 낙찰 없이 건너뛰기(스킵) 처리할까요?")) {
      return;
    }

    busyId = reviewId;
    render();
    try {
      const res = await client.apiFetch(
        `/api/stores/damine/band/winner-mention/review-queue/${encodeURIComponent(reviewId)}/resolve`,
        {
          method: "POST",
          body: JSON.stringify({
            action,
            buyer_nickname: action === "post" ? String(nickname || "").trim() : "",
            winning_price_krw: action === "post" ? Number(priceKrw || 0) : 0,
            dry_run: false,
          }),
        }
      );
      if (res && res.ok === false) {
        const failMsg =
          res?.result?.error ||
          res?.error ||
          "낙찰 @멘션 등록에 실패했습니다. 밴드 게시글을 확인 후 다시 시도해 주세요.";
        showToast?.(`등록 실패: ${failMsg}`, "error");
        await load({ force: true });
        return;
      }
      if (res?.auto_reopen_triggered) {
        showToast?.(
          "마지막 미확인 낙찰자 처리 완료! 밴드 동기화 후 댓글이 자동 오픈됩니다.",
          "ok"
        );
      } else if (action === "post") {
        const st = String(res?.result?.status || "");
        if (st === "SKIPPED") {
          showToast?.("이미 낙찰 댓글이 등록되어 있어 완료 처리했습니다.", "ok");
        } else {
          showToast?.("낙찰 @멘션 등록 완료!", "ok");
        }
      } else {
        showToast?.("건너뛰기 처리 완료", "ok");
      }
      await load({ force: true });
    } catch (err) {
      showToast?.(`처리 실패: ${err.message || err}`, "error");
    } finally {
      busyId = "";
      render();
    }
  }

  function render() {
    if (!currentData) return;
    const items = Array.isArray(currentData.items) ? currentData.items : [];
    const closing = currentData.closing_status || {};
    const commentsClosed = Boolean(closing.comments_closed_now);
    const unconfirmedCountAvailable = closing.unconfirmed_count_available !== false;
    const emergencyTime = closing.emergency_open_time || "22:00";

    const headerHtml = `
      <div class="card" style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px;border-left:4px solid var(--accent-amber);">
        <div>
          <div style="font-size:16px;font-weight:800;">⚠️ 다미네 미확인 낙찰자 확인 (${items.length}건)</div>
          <div style="font-size:12px;color:rgb(var(--theme-muted));margin-top:4px;">
            ${
              !unconfirmedCountAvailable
                ? "⚠️ 미확인 판매 건수를 확인할 수 없어 자동 댓글 오픈이 보류됩니다. 원장 상태를 확인해 주세요."
                : commentsClosed
                ? `🔒 현재 밴드 댓글 마감 중 · 미확인 건 처리 완료 시 동기화 후 자동 오픈 (${escapeHtml(emergencyTime)} 비상 자동 오픈)`
                : `🔓 현재 밴드 댓글 오픈 상태 (${escapeHtml(emergencyTime)} 안전장치 활성)`
            }
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" id="unconfirmedRefreshBtn" class="btn">↻ 새로고침</button>
          <button type="button" id="unconfirmedReopenBtn" class="btn btn-primary" ${reopening ? "disabled" : ""}>
            ${reopening ? "오픈 중..." : "🔓 지금 댓글 오픈"}
          </button>
        </div>
      </div>
    `;

    if (!items.length) {
      container.innerHTML =
        headerHtml +
        `
        <div class="card" style="padding:28px;text-align:center;color:rgb(var(--theme-muted));">
          <div style="font-size:24px;margin-bottom:8px;">✅</div>
          <div style="font-weight:700;">확인 대기 중인 미확인 낙찰자가 없습니다.</div>
        </div>
      `;
      bindHeaderEvents();
      return;
    }

    const cardsHtml = items
      .map((item) => {
        const rid = String(item.review_id || "");
        const candidates = Array.isArray(item.candidates) ? item.candidates : [];
        const suggestedBuyer = String(item.suggested_buyer || candidates[0]?.author || "");
        const suggestedPrice = Number(
          item.suggested_price_krw || item.starting_price_krw || 5000
        );
        const isBusy = busyId === rid;

        const candHtml = candidates
          .map((c, idx) => {
            const author = String(c.author || "");
            const body = String(c.body || "");
            const price = Number(c.suggested_price_krw || suggestedPrice);
            const active = author === suggestedBuyer;
            return `
              <button type="button"
                class="btn unconfirmed-cand-btn ${active ? "btn-primary" : ""}"
                data-rid="${escapeHtml(rid)}"
                data-author="${escapeHtml(author)}"
                data-price="${escapeHtml(String(price))}"
                style="justify-content:flex-start;text-align:left;gap:6px;padding:8px 10px;">
                <span style="font-weight:700;">${idx + 1}. ${escapeHtml(author)}</span>
                <span class="chip">${escapeHtml(body)}</span>
                <span style="margin-left:auto;font-size:12px;opacity:0.85;">${escapeHtml(formatKrw(price))}</span>
              </button>
            `;
          })
          .join("");

        return `
          <article class="card" data-review-card="${escapeHtml(rid)}" style="display:flex;flex-direction:column;gap:10px;padding:14px;">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
              <div style="font-weight:800;font-size:14px;line-height:1.35;">${escapeHtml(item.title || "게시글")}</div>
              ${
                item.post_url
                  ? `<a href="${escapeHtml(item.post_url)}" target="_blank" rel="noopener noreferrer" class="btn" style="white-space:nowrap;font-size:12px;">밴드 보기 ↗</a>`
                  : ""
              }
            </div>
            <div class="chip warn" style="align-self:flex-start;">${escapeHtml(item.review_reason || "수동 낙찰자 확인 필요")}</div>
            <div style="display:flex;flex-direction:column;gap:6px;">
              <div style="font-size:12px;font-weight:700;color:rgb(var(--theme-muted));">입찰 후보 댓글 (클릭해서 낙찰자 선택)</div>
              ${candHtml || '<div style="font-size:12px;color:rgb(var(--theme-muted));">후보 댓글 없음</div>'}
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:4px;">
              <input type="text" class="input unconfirmed-nick-input" data-rid="${escapeHtml(rid)}" value="${escapeHtml(suggestedBuyer)}" placeholder="낙찰자 닉네임" style="flex:1;min-width:140px;" />
              <input type="number" class="input unconfirmed-price-input" data-rid="${escapeHtml(rid)}" value="${escapeHtml(String(suggestedPrice))}" step="1000" min="1000" placeholder="금액(원)" style="width:110px;" />
              <button type="button" class="btn btn-primary unconfirmed-post-btn" data-rid="${escapeHtml(rid)}" ${isBusy ? "disabled" : ""}>
                ${isBusy ? "등록 중..." : "✅ @멘션 등록"}
              </button>
              <button type="button" class="btn unconfirmed-skip-btn" data-rid="${escapeHtml(rid)}" ${isBusy ? "disabled" : ""}>
                스킵
              </button>
            </div>
          </article>
        `;
      })
      .join("");

    container.innerHTML =
      headerHtml + `<div style="display:flex;flex-direction:column;gap:12px;">${cardsHtml}</div>`;
    bindHeaderEvents();

    container.querySelectorAll(".unconfirmed-cand-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.dataset.rid;
        const card = container.querySelector(`[data-review-card="${CSS.escape(rid)}"]`);
        if (!card) return;
        card.querySelectorAll(".unconfirmed-cand-btn").forEach((b) =>
          b.classList.toggle("btn-primary", b === btn)
        );
        const nickEl = card.querySelector(".unconfirmed-nick-input");
        const priceEl = card.querySelector(".unconfirmed-price-input");
        if (nickEl) nickEl.value = btn.dataset.author || "";
        if (priceEl && btn.dataset.price) priceEl.value = btn.dataset.price;
      });
    });

    container.querySelectorAll(".unconfirmed-post-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.dataset.rid;
        const card = container.querySelector(`[data-review-card="${CSS.escape(rid)}"]`);
        const nick = card?.querySelector(".unconfirmed-nick-input")?.value || "";
        const price = card?.querySelector(".unconfirmed-price-input")?.value || 0;
        void handleResolve(rid, "post", nick, price);
      });
    });

    container.querySelectorAll(".unconfirmed-skip-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        void handleResolve(btn.dataset.rid, "skip", "", 0);
      });
    });
  }

  function bindHeaderEvents() {
    container
      .querySelector("#unconfirmedRefreshBtn")
      ?.addEventListener("click", () => void load({ force: true }));
    container
      .querySelector("#unconfirmedReopenBtn")
      ?.addEventListener("click", () => void handleReopenComments());
  }

  return {
    load,
    refresh: () => load({ force: true }),
  };
}
