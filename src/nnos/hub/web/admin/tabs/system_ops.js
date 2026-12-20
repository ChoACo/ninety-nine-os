/**
 * Admin Command Center v3 — Tokens & Server PC Control tab event handlers.
 */
import { showToast } from "/shared/hud.js";
import { client, toastHost } from "../core/context.js?v=341";
import { openQrModal } from "../core/qr_modal.js?v=341";

const publicOrigin = "https://os.ninety-nine-vintage.store";

async function resolveApkDownloadUrl(filename) {
  try {
    const res = await fetch(`/download/${filename}/status`, { cache: "no-store" });
    if (res.ok) {
      const st = await res.json();
      if (st?.available && st?.download_url) {
        return `${publicOrigin}${st.download_url}`;
      }
    }
  } catch {
    // Fall back to the stable download path below.
  }
  return `${publicOrigin}/download/${filename}`;
}

export function bindTokenHandlers({ host, tokens, origin, renderSystemView }) {
  document.getElementById("createTokForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const label = document.getElementById("tokLabel").value.trim();
    if (!label) {
      showToast(toastHost, "토큰 이름을 입력하세요.", { kind: "error" });
      return;
    }
    const store_scope = document.getElementById("tokScope").value;
    const submitBtn = e.currentTarget?.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      await client.apiFetch("/api/hub/tokens", {
        method: "POST",
        body: JSON.stringify({ label, role: "pickup", store_scope }),
      });
      showToast(toastHost, "새 매장 픽업 토큰이 발급되었습니다.", { kind: "success" });
      client.invalidateCache("/api/hub/tokens");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `토큰 발급 실패: ${err?.message || err}`, { kind: "error" });
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  document.getElementById("openApkAdminQrBtn")?.addEventListener("click", async () => {
    const displayValue = await resolveApkDownloadUrl("99-os.apk");
    openQrModal({
      tokenId: "apk-admin",
      title: "📱 99 OS (어드민 전용) 앱 다운로드 QR",
      subtitle: "어드민 관제·로테이션·재고·밴드 제어용 Android 앱 (/admin)",
      qrUrlOverride: `/api/hub/apk-qr?origin=${encodeURIComponent(publicOrigin)}&target=admin`,
      displayValue,
      isApk: true,
    });
  });
  document.getElementById("openApkPickupQrBtn")?.addEventListener("click", async () => {
    const displayValue = await resolveApkDownloadUrl("99-pickup.apk");
    openQrModal({
      tokenId: "apk-pickup",
      title: "📦 99 픽업 (매장 픽업 전용) 앱 다운로드 QR",
      subtitle: "매장 직원 픽업 체크·입금확인 전용 Android 앱 (/pickup)",
      qrUrlOverride: `/api/hub/apk-qr?origin=${encodeURIComponent(publicOrigin)}&target=pickup`,
      displayValue,
      isApk: true,
    });
  });

  host.querySelectorAll(".open-qr-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tid = String(btn.dataset.id || "");
      const matched = tokens.find((t) => String(t.token_id || "") === tid);
      const rawTok = tid === "master" ? String(client.getToken() || "") : String(matched?.token || "");
      openQrModal({
        tokenId: tid,
        title: btn.dataset.title,
        subtitle: `${btn.dataset.sub} · 전용 토큰 QR`,
        rawToken: rawTok,
      });
    });
  });

  host.querySelectorAll(".rot-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (
        !window.confirm(
          "이 픽업 토큰을 재발급하시겠습니까?\n기존 토큰으로 연결된 픽업 기기는 새 QR을 다시 스캔해야 합니다.",
        )
      ) {
        return;
      }
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/rotate`, {
          method: "POST",
          body: JSON.stringify({}),
        });
        showToast(toastHost, "토큰이 재발급되었습니다.", { kind: "success" });
        client.invalidateCache("/api/hub/tokens");
        void renderSystemView();
      } catch (err) {
        showToast(toastHost, `토큰 재발급 실패: ${err?.message || err}`, { kind: "error" });
        btn.disabled = false;
      }
    });
  });

  host.querySelectorAll(".rev-tok-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!window.confirm("이 픽업 토큰을 즉시 폐기하시겠습니까?")) return;
      btn.disabled = true;
      try {
        await client.apiFetch(`/api/hub/tokens/${encodeURIComponent(btn.dataset.id)}/revoke`, {
          method: "POST",
          body: JSON.stringify({}),
        });
        showToast(toastHost, "토큰이 즉시 폐기되었습니다.", { kind: "warning" });
        client.invalidateCache("/api/hub/tokens");
        void renderSystemView();
      } catch (err) {
        showToast(toastHost, `토큰 폐기 실패: ${err?.message || err}`, { kind: "error" });
        btn.disabled = false;
      }
    });
  });
}

export function bindSystemActionHandlers({ renderSystemView }) {
  document.getElementById("customPushForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const target_token_id = document.getElementById("customPushTarget")?.value || "all_pickup";
    const title = (document.getElementById("customPushTitle")?.value || "").trim() || "매장 안내";
    const bodyText = (document.getElementById("customPushBody")?.value || "").trim();
    if (!bodyText) {
      showToast(toastHost, "알림 메시지를 입력해 주세요.");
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
        res.total > 0 ? `기기 ${res.sent}/${res.total}대 + 실시간 알림` : "실시간 인앱 알림 & 히스토리 기록";
      showToast(toastHost, `📲 알림 발송 완료 (${pushSummary})`);
      const bodyInp = document.getElementById("customPushBody");
      if (bodyInp) bodyInp.value = "";
    } catch (err) {
      showToast(toastHost, `알림 발송 실패: ${err.message}`);
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  document.getElementById("hubBackupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubBackupBtn");
    if (btn) btn.disabled = true;
    try {
      await client.apiFetch("/api/hub/backup/run", { method: "POST", body: JSON.stringify({}) });
      showToast(toastHost, "SQLite 백업이 완료되었습니다.", { kind: "success" });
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
        `서버 디스크 정리 완료: ${Number(res.removed_files || 0)}건 삭제 (${Number(res.freed_mb || 0).toFixed(1)} MB 확보)`,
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

  document.getElementById("hubLogsBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubLogsBtn");
    const pre = document.getElementById("hubLogsPre");
    if (!pre) return;
    if (btn) btn.disabled = true;
    pre.style.display = "block";
    pre.textContent = "최근 로그를 불러오는 중...";
    try {
      const res = await client.apiFetch("/api/hub/logs/tail?lines=120");
      pre.textContent = (res.lines || []).join("\n") || "로그가 비어 있습니다.";
      pre.scrollTop = pre.scrollHeight;
    } catch (err) {
      pre.textContent = `로그 불러오기 실패: ${err?.message || err}`;
      showToast(toastHost, `로그 불러오기 실패: ${err?.message || err}`, { kind: "error" });
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("hubSessionWatchdogBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubSessionWatchdogBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/sessions/watchdog", {
        method: "POST",
        body: JSON.stringify({ notify_on_logout: true }),
      });
      const alerts = Array.isArray(res.band_session_alerts) ? res.band_session_alerts.length : 0;
      showToast(
        toastHost,
        alerts > 0 ? `세션 점검 완료: 주의 ${alerts}건 발견` : "세션 점검 완료: 모든 밴드 세션 정상",
        { kind: alerts > 0 ? "warning" : "success" },
      );
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `세션 점검 실패: ${err?.message || err}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("hubChromeCleanupBtn")?.addEventListener("click", async () => {
    const btn = document.getElementById("hubChromeCleanupBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/chrome/cleanup", {
        method: "POST",
        body: JSON.stringify({}),
      });
      const killed = Number(res.killed_count ?? res.killed ?? 0);
      showToast(toastHost, `좀비 Chrome 정리 완료 (${killed}건 종료)`, { kind: "success" });
    } catch (err) {
      showToast(toastHost, `Chrome 정리 실패: ${err?.message || err}`, { kind: "error", durationMs: 4500 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  const runSelfUpdate = async (forceRestart) => {
    const btn = document.getElementById(forceRestart ? "hubRestartBtn" : "hubUpdateBtn");
    if (forceRestart && !window.confirm("v3 서버를 지금 재시작할까요? (약 5~10초 연결이 끊깁니다)")) {
      return;
    }
    if (btn) btn.disabled = true;
    try {
      const res = await client.apiFetch("/api/hub/self-update", {
        method: "POST",
        body: JSON.stringify({ branch: "v3", force_restart: forceRestart }),
      });
      const rev = res.before && res.after ? ` (${res.before} → ${res.after})` : "";
      const msg = res.message || (res.restarting ? `재시작 중입니다${rev}` : `이미 최신 상태입니다${rev}`);
      showToast(toastHost, msg, { kind: "success", durationMs: 5000 });
    } catch (err) {
      showToast(toastHost, `업데이트 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  document.getElementById("hubUpdateBtn")?.addEventListener("click", () => void runSelfUpdate(false));
  document.getElementById("hubRestartBtn")?.addEventListener("click", () => void runSelfUpdate(true));

  document.getElementById("hubRebootPcBtn")?.addEventListener("click", async () => {
    if (!window.confirm("서버 PC(Windows)를 지금 재부팅할까요?\n약 1~2분 동안 연결이 끊긴 뒤 자동으로 복구됩니다.")) {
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
      showToast(toastHost, res.message || "서버 PC 재부팅이 시작되었습니다.", { kind: "warning", durationMs: 6000 });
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
          ? `자동 로그인(${res.username || "나"}) 및 매일 ${res.daily_reboot_time || "03:00"} 재부팅 스케줄 등록 완료`
          : `설정 일부 보류: ${(res.errors || []).join(", ") || "관리자 권한 확인 필요"}`,
        { kind: ok ? "success" : "warning", durationMs: 5000 },
      );
      client.invalidateCache("/api/hub/diagnostics");
      void renderSystemView();
    } catch (err) {
      showToast(toastHost, `자동 재부팅 설정 실패: ${err.message}`, { kind: "error", durationMs: 5000 });
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}
