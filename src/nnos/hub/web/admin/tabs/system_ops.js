/**
 * Admin Command Center v3 — Tokens & Server PC Control tab event handlers.
 */
import { showToast } from "/shared/hud.js";
import { client, hud, state, storeLabel, toastHost } from "../core/context.js?v=304";
import { updateLiveBandJob, updateMobileNavIndicators } from "../core/live_ops.js?v=304";
import { openQrModal } from "../core/qr_modal.js?v=304";

export function bindSystemHandlers({ host, tokens, origin, renderSystemView }) {
  document.getElementById("createTokForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const label = document.getElementById("tokLabel").value.trim();
    const store_scope = document.getElementById("tokScope").value;
    await client.apiFetch("/api/hub/tokens", {
      method: "POST",
      body: JSON.stringify({ label, role: "pickup", store_scope }),
    });
    showToast(toastHost, "새 매장 픽업 토큰을 발급했습니다.", { kind: "success" });
    client.invalidateCache("/api/hub/tokens");
    void renderSystemView();
  });

  document.getElementById("openApkQrBtn")?.addEventListener("click", () => {
    openQrModal({
      tokenId: "apk",
      title: "📲 99 OS Android 앱 다운로드 QR",
      subtitle: "폰 기본 카메라로 스캔하면 앱(.apk) 다운로드로 바로 연결됩니다.",
      qrUrlOverride: `/api/hub/apk-qr?origin=${encodeURIComponent(origin)}`,
      displayValue: `${origin}/download/99-os.apk`,
      isApk: true,
    });
  });
  host.querySelectorAll(".open-qr-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tid = String(btn.dataset.id || "");
      const matched = tokens.find((t) => String(t.token_id || "") === tid);
      const rawTok = tid === "master" ? String(master.token || "") : String(matched?.token || "");
      openQrModal({
        tokenId: tid,
        title: btn.dataset.title,
        subtitle: `${btn.dataset.sub} · 순수 토큰 전용 QR`,
        rawToken: rawTok,
      });
    });
  });
  host.querySelectorAll(".copy-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.url);
        showToast(toastHost, "접속 링크를 복사했습니다.");
      } catch {
        showToast(toastHost, btn.dataset.url);
      }
    });
  });
  const rawTokenById = new Map(tokens.map((t) => [String(t.token_id || ""), String(t.token || "")]));
  host.querySelectorAll(".copy-raw-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const raw = rawTokenById.get(String(btn.dataset.id || "")) || "";
      if (!raw) return;
      try {
        await navigator.clipboard.writeText(raw);
        showToast(toastHost, "픽업 토큰 값을 복사했습니다.");
      } catch {
        showToast(toastHost, raw);
      }
    });
  });
  host.querySelectorAll(".alert-tok-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sel = document.getElementById("customPushTarget");
      const bodyInp = document.getElementById("customPushBody");
      if (sel) sel.value = btn.dataset.id || "all_pickup";
      bodyInp?.scrollIntoView({ behavior: "smooth", block: "center" });
      bodyInp?.focus();
      showToast(toastHost, `[${btn.dataset.label || "픽업"}] 대상이 선택되었습니다.`);
    });
  });

  document.getElementById("customPushForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const target_token_id = document.getElementById("customPushTarget")?.value || "all_pickup";
    const title = (document.getElementById("customPushTitle")?.value || "").trim() || "매장 안내";
    const bodyText = (document.getElementById("customPushBody")?.value || "").trim();
    if (!bodyText) {
      showToast(toastHost, "알림 메시지 내용을 입력하세요.");
      return;
    }
    const submitBtn = document.getElementById("customPushSubmitBtn");
    if (submitBtn) submitBtn.disabled = true;
    try {
      const res = await client.apiFetch("/api/push/send-custom", {
        method: "POST",
        body: JSON.stringify({ target_token_id, title, body: bodyText, urgent: true }),
      });
      const pushSummary =
        res.total > 0 ? `푸시 ${res.sent}/${res.total}대 + 실시간 알림` : "실시간 인앱 알림 & 히스토리 기록";
      showToast(toastHost, `📢 알림 발송 완료 (${pushSummary})`);
      const bodyInp = document.getElementById("customPushBody");
      if (bodyInp) bodyInp.value = "";
    } catch (err) {
      showToast(toastHost, `알림 발송 실패: ${err.message}`);
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  host.querySelectorAll(".rot-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/rotate`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 재발급했습니다.", { kind: "success" });
      client.invalidateCache("/api/hub/tokens");
      void renderSystemView();
    });
  });
  host.querySelectorAll(".rev-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/revoke`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      showToast(toastHost, "토큰을 즉시 폐기했습니다.", { kind: "warning" });
      client.invalidateCache("/api/hub/tokens");
      void renderSystemView();
    });
  });

  const triggerHubBandScan = async (mode, days) => {
    const sid = encodeURIComponent(state.activeStore);
    try {
      const res = await client.apiFetch(`/api/stores/${sid}/band/scan/start`, {
        method: "POST",
        body: JSON.stringify({ mode, days }),
      });
      if (res && res.job) {
        updateLiveBandJob(res.job);
      }
      showToast(
        toastHost,
        `[${storeLabel(state.activeStore)}] 서버 PC 밴드 ${days}일 스캔을 시작했습니다.`,
        { kind: "success" },
      );
      scheduleLiveOpsRefresh(600);
    } catch (err) {
      showToast(toastHost, `밴드 스캔 시작 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    }
  };
  document.getElementById("hubBandScanQuickBtn")?.addEventListener("click", () => void triggerHubBandScan("incremental", 3));
  document.getElementById("hubBandScanFullBtn")?.addEventListener("click", () => void triggerHubBandScan("full", 30));
  document.getElementById("hubBunjangSold30dBtn")?.addEventListener("click", async () => {
    const sid = encodeURIComponent(state.activeStore);
    const btn = document.getElementById("hubBunjangSold30dBtn");
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch(`/api/stores/${sid}/bunjang/sync/start`, {
        method: "POST",
        body: JSON.stringify({ mode: "sold_30d", days: 30 }),
      });
      showToast(
        toastHost,
        `[${storeLabel(state.activeStore)}] 서버 PC 번장 30일 판매완료 동기화를 시작했습니다.`,
        { kind: "success" },
      );
      scheduleLiveOpsRefresh(600);
    } catch (err) {
      showToast(toastHost, `번장 30일 판매완료 동기화 실패: ${err.message}`, {
        kind: "error",
        durationMs: 4500,
      });
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("hubBackupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubBackupBtn");
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch("/api/hub/backup/run", { method: "POST", body: JSON.stringify({}) });
      showToast(toastHost, "SQLite 백업을 완료했습니다.", { kind: "success" });
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `백업 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubStorageCleanupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubStorageCleanupBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/storage/cleanup", {
        method: "POST",
        body: JSON.stringify({ dry_run: false }),
      });
      showToast(
        toastHost,
        `서버 디스크 정리 완료: ${Number(res.removed_files || 0)}개 삭제 (${Number(res.freed_mb || 0).toFixed(1)} MB 확보)`,
        { kind: "success" },
      );
      client.invalidateCache("/api/hub/storage/status");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `디스크 정리 실패: ${err.message}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubChromeBtn")?.addEventListener("click", async () => {
    await client.apiFetch("/api/hub/chrome/cleanup", { method: "POST", body: JSON.stringify({}) });
    showToast(toastHost, "유휴 크롬 프로세스를 정리했습니다.");
  });
  document.getElementById("hubLogsBtn")?.addEventListener("click", async () => {
    const pre = document.getElementById("hubLogsPre");
    if (!pre) return;
    pre.style.display = "block";
    pre.textContent = "허브 로그 불러오는 중...";
    const res = await client.apiFetch("/api/hub/logs/tail?lines=120");
    pre.textContent = (res.lines || []).join("\n") || "로그가 비어 있습니다.";
    pre.scrollTop = pre.scrollHeight;
  });
  const runSelfUpdate = async (forceRestart) => {
    const btn = document.getElementById(forceRestart ? "hubRestartBtn" : "hubUpdateBtn");
    if (forceRestart && !window.confirm("v3 서버를 원격으로 재기동할까요? (약 5초간 연결이 끊깁니다)")) {
      return;
    }
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/self-update", {
        method: "POST",
        body: JSON.stringify({ branch: "v3", force_restart: forceRestart }),
      });
      const rev = res.before && res.after ? ` (${res.before} → ${res.after})` : "";
      const msg = res.message || (res.restarting ? `재기동 예약됨${rev}` : `이미 최신 버전입니다${rev}`);
      showToast(toastHost, msg, { kind: "success", durationMs: 5000 });
    } catch (err) {
      showToast(toastHost, `원격 작업 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  document.getElementById("hubUpdateBtn")?.addEventListener("click", () => void runSelfUpdate(false));
  document.getElementById("hubRestartBtn")?.addEventListener("click", () => void runSelfUpdate(true));
  document.getElementById("hubRebootPcBtn")?.addEventListener("click", async () => {
    if (!window.confirm("서버 PC(Windows)를 완전히 재부팅할까요?\n약 1~2분간 연결이 끊긴 뒤 자동 로그인되어 복구됩니다.")) {
      return;
    }
    const btn = document.getElementById("hubRebootPcBtn");
    if (btn) btn.disabled = true;
    try {
      let res = await client.apiFetch("/api/hub/system/reboot", {
        method: "POST",
        body: JSON.stringify({ force: false }),
      });
      if (res.blocked_by_lockout) {
        if (window.confirm(`${res.message}\n그래도 지금 강제 재부팅할까요?`)) {
          res = await client.apiFetch("/api/hub/system/reboot", {
            method: "POST",
            body: JSON.stringify({ force: true }),
          });
        } else {
          return;
        }
      }
      showToast(toastHost, res.message || "서버 PC 재부팅을 시작했습니다.", { kind: "warning", durationMs: 6000 });
    } catch (err) {
      showToast(toastHost, `서버 PC 재부팅 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  document.getElementById("hubConfigRebootBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubConfigRebootBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/system/configure-reboot", {
        method: "POST",
        body: JSON.stringify({}),
      });
      const ok = Boolean(res.autologon_ok) && Boolean(res.daily_reboot_ok);
      showToast(
        toastHost,
        ok
          ? `자동 로그인(${res.username || "나"}) 및 매일 ${res.daily_reboot_time || "03:00"} 재부팅 스케줄 확인 완료`
          : `설정 일부 미완료: ${(res.errors || []).join(", ") || "관리자 권한 확인 필요"}`,
        { kind: ok ? "success" : "warning", durationMs: 5000 },
      );
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `자동 재부팅 설정 확인 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}
