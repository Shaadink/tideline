import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { api, clearToken, RequestFailed, setToken, token } from "./api";
import { CaseView } from "./components/CaseView";
import { Inbox } from "./components/Inbox";
import { VesselView } from "./components/VesselView";
import { isLanguage, LANGUAGES, setLanguage } from "./i18n";
import type { InboxPage, CaseDetail, VesselView as VesselData } from "./types";

// The shell: which queue, which case, which hull, and what to do when the API refuses.
//
// Errors are rendered from the API's own code and message, with the request id, in an element
// with role="alert" so a screen reader announces a refusal instead of leaving a user pressing a
// button that silently does nothing.

type Queue = "inbox" | "mine" | "approvals" | "breaching";
type Screen =
  | { readonly kind: "queue" }
  | { readonly kind: "case"; readonly caseId: string }
  | { readonly kind: "vessel"; readonly vesselKey: string };

function messageFor(error: unknown, t: (key: string) => string): string {
  if (error instanceof RequestFailed) {
    const known = t(`errors.${error.code}`);
    const text = known.startsWith("errors.") ? error.message : known;
    return error.requestId === undefined ? text : `${text} (${error.requestId})`;
  }
  return error instanceof Error ? error.message : t("errors.generic");
}

export function App(): JSX.Element {
  const { t, i18n } = useTranslation();
  const [bearer, setBearer] = useState(token());
  const [draft, setDraft] = useState("");
  const [queue, setQueue] = useState<Queue>("inbox");
  const [screen, setScreen] = useState<Screen>({ kind: "queue" });
  const [page, setPage] = useState<InboxPage | null>(null);
  const [detail, setDetail] = useState<CaseDetail | null>(null);
  const [vessel, setVessel] = useState<VesselData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(
    async (which: Queue): Promise<void> => {
      setError(null);
      try {
        const loaded =
          which === "mine"
            ? await api.mine()
            : which === "approvals"
              ? await api.approvals()
              : which === "breaching"
                ? await api.breaching()
                : await api.inbox();
        setPage(loaded);
      } catch (failure) {
        setError(messageFor(failure, t));
      }
    },
    [t],
  );

  useEffect(() => {
    if (bearer !== "" && screen.kind === "queue") {
      void load(queue);
    }
  }, [bearer, queue, screen.kind, load]);

  const openCase = useCallback(
    async (caseId: string): Promise<void> => {
      setError(null);
      try {
        setDetail(await api.caseDetail(caseId));
        setScreen({ kind: "case", caseId });
      } catch (failure) {
        setError(messageFor(failure, t));
      }
    },
    [t],
  );

  const openVessel = useCallback(
    async (vesselKey: string): Promise<void> => {
      setError(null);
      try {
        setVessel(await api.vessel(vesselKey));
        setScreen({ kind: "vessel", vesselKey });
      } catch (failure) {
        setError(messageFor(failure, t));
      }
    },
    [t],
  );

  const act = useCallback(
    async (operation: () => Promise<unknown>, caseId: string): Promise<void> => {
      setBusy(true);
      setError(null);
      try {
        await operation();
        setDetail(await api.caseDetail(caseId));
      } catch (failure) {
        setError(messageFor(failure, t));
      } finally {
        setBusy(false);
      }
    },
    [t],
  );

  if (bearer === "") {
    return (
      <main className="signin">
        <h1>{t("app.title")}</h1>
        <p>{t("app.subtitle")}</p>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            setToken(draft);
            setBearer(draft.trim());
          }}
        >
          <label htmlFor="token">{t("app.signIn")}</label>
          <input
            id="token"
            type="password"
            autoComplete="off"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            aria-describedby="token-hint"
            data-testid="token"
          />
          <p id="token-hint" className="muted">
            {t("app.signInHint")}
          </p>
          <button type="submit" className="primary" data-testid="sign-in">
            {t("app.signInAction")}
          </button>
        </form>
      </main>
    );
  }

  const actorId = detail?.assignee_id ?? "";

  return (
    <>
      <a className="skip" href="#main">
        {t("app.skipToContent")}
      </a>
      <header className="top">
        <h1>{t("app.title")}</h1>
        <nav aria-label={t("queues.inbox")}>
          {(["inbox", "mine", "approvals", "breaching"] as const).map((which) => (
            <button
              key={which}
              type="button"
              aria-current={queue === which && screen.kind === "queue" ? "page" : undefined}
              onClick={() => {
                setQueue(which);
                setScreen({ kind: "queue" });
              }}
              data-testid={`queue-${which}`}
            >
              {t(`queues.${which}`)}
            </button>
          ))}
        </nav>
        <div className="top-right">
          <label htmlFor="language">{t("app.language")}</label>
          <select
            id="language"
            value={i18n.language}
            onChange={(event) => {
              const value = event.target.value;
              if (isLanguage(value)) {
                void setLanguage(value);
              }
            }}
            data-testid="language"
          >
            {LANGUAGES.map((code) => (
              <option key={code} value={code}>
                {code.toUpperCase()}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => {
              clearToken();
              setBearer("");
            }}
          >
            {t("app.signOut")}
          </button>
        </div>
      </header>

      {error !== null && (
        <p className="alarm" role="alert" data-testid="error">
          {error}
        </p>
      )}

      <main id="main">
        {screen.kind === "queue" &&
          (page === null ? (
            <p>{t("app.loading")}</p>
          ) : (
            <Inbox
              page={page}
              caption={t(`queues.${queue}`)}
              {...(queue === "approvals" ? { emptyMessage: t("queues.emptyApprovals") } : {})}
              onOpen={(caseId) => void openCase(caseId)}
            />
          ))}

        {screen.kind === "case" && detail !== null && (
          <CaseView
            detail={detail}
            actorId={actorId}
            busy={busy}
            onBack={() => setScreen({ kind: "queue" })}
            onAssign={() => void act(() => api.assign(detail.case_id, "me"), detail.case_id)}
            onNote={(body, supersedes) =>
              void act(() => api.addNote(detail.case_id, body, supersedes), detail.case_id)
            }
            onPropose={(outcome, rationale) =>
              void act(() => api.propose(detail.case_id, outcome, rationale), detail.case_id)
            }
            onApprove={(note) => void act(() => api.approve(detail.case_id, note), detail.case_id)}
            onReject={(reason) => void act(() => api.reject(detail.case_id, reason), detail.case_id)}
            onAwaitInfo={(reason) =>
              void act(() => api.requestInfo(detail.case_id, reason), detail.case_id)
            }
            onResume={() => void act(() => api.resume(detail.case_id, ""), detail.case_id)}
            onOpenVessel={(vesselKey) => void openVessel(vesselKey)}
          />
        )}

        {screen.kind === "vessel" && vessel !== null && (
          <VesselView view={vessel} onBack={() => setScreen({ kind: "queue" })} />
        )}
      </main>
    </>
  );
}
