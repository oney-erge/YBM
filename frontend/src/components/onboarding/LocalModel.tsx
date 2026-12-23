import { useState } from "react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Skeleton } from "@/components/ui/skeleton"
import { ApiError, type ModelDownload, type SetupDetect } from "@/lib/api"
import {
  useModelDownload,
  useSelectLocalModel,
  useSetupDetect,
  useStopModelDownload,
} from "@/lib/queries"

const GB = 1_000_000_000
const LINK_AS_BUTTON =
  "inline-flex h-7 items-center rounded-lg bg-primary px-3 text-sm font-medium text-primary-foreground hover:bg-primary/80"

/**
 * A model on this computer, from nothing to in use, shared by the first-run
 * wizard and Settings: find Ollama, offer the models that fit, download one
 * with its progress shown, and use it when it is there.
 *
 * It replaces a list of presets whose text promised an installation and a
 * download that no code did.
 */
export function LocalModel({ onReady }: { onReady: () => void }) {
  const { data: detect } = useSetupDetect(true)
  const { data: progress } = useModelDownload()
  const select = useSelectLocalModel()
  const download = progress?.download ?? null
  // A download that ended before this page was opened is not news.
  const [followed, setFollowed] = useState<string | null>(null)
  const active = download?.state === "running" || download?.state === "stopping"
  if (active && download && followed !== download.id) setFollowed(download.id)

  function choose(model: string) {
    select.mutate(model, {
      onSuccess: (answer) => {
        const { using, download: begun } = answer as { using: string | null; download: ModelDownload | null }
        if (begun) setFollowed(begun.id)
        if (using) {
          toast.success(`${using} is in use.`)
          onReady()
        }
      },
      onError: (err) => toast.error(err instanceof ApiError ? err.message : "Could not use this model."),
    })
  }

  if (!detect) return <Skeleton className="h-24 w-full" />
  if (download && active) return <Downloading download={download} />
  if (download && download.id === followed && download.state === "done") {
    return (
      <Panel badge="Ready">
        <p className="text-sm">{download.note}</p>
        <Button size="sm" className="self-start" onClick={onReady}>
          Continue
        </Button>
      </Panel>
    )
  }

  return (
    <div className="flex flex-col gap-3">
      {download && download.id === followed && download.state === "failed" && (
        <p role="alert" className="text-sm text-destructive">
          The download of {download.model} did not finish: {download.error}
        </p>
      )}
      {download && download.id === followed && download.state === "stopped" && (
        <p className="text-xs text-muted-foreground">
          Stopped. What was downloaded is kept, and choosing {download.model} again continues from there.
        </p>
      )}
      {detect.ollama.reachable ? (
        <Choices detect={detect} pending={select.isPending} onChoose={choose} />
      ) : (
        <GetOllama container={detect.in_container} />
      )}
    </div>
  )
}

function Panel({ badge, children }: { badge: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-2 rounded-md border border-border bg-muted/30 p-3">
      <Badge variant="secondary" className="w-fit">
        {badge}
      </Badge>
      {children}
    </div>
  )
}

function GetOllama({ container }: { container: boolean }) {
  return (
    <Panel badge="Needs Ollama">
      <p className="text-sm">
        YBM runs its model with Ollama, a free program. Install it, then come back here. This page notices by itself.
      </p>
      {container && (
        <p className="text-xs text-muted-foreground">
          YBM is running in a container. Install Ollama on the computer itself, or start the one that comes with YBM:{" "}
          <code className="font-mono">docker compose --profile ollama up -d</code>
        </p>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <a href="https://ollama.com/download" target="_blank" rel="noreferrer" className={LINK_AS_BUTTON}>
          Get Ollama
        </a>
        <span role="status" className="text-xs text-muted-foreground">
          Waiting for Ollama...
        </span>
      </div>
      <Replays />
    </Panel>
  )
}

function Choices({ detect, pending, onChoose }: { detect: SetupDetect; pending: boolean; onChoose: (model: string) => void }) {
  const offered = new Set(detect.local_models.map((model) => model.tag))
  const others = detect.ollama.models.filter((model) => !offered.has(model))
  const nothingYet = detect.ollama.models.length === 0
  return (
    <div className="flex flex-col gap-2">
      {[...detect.local_models]
        .sort((a, b) => Number(b.recommended) - Number(a.recommended))
        .map((model) => (
          <Button
            key={model.tag}
            // One suggestion: the installed model when there is one, else the
            // one that fits this computer.
            variant={(nothingYet ? model.recommended : model.tag === detect.ollama.recommended) ? "default" : "outline"}
            className="h-auto w-full flex-col items-start gap-0.5 py-2 text-left whitespace-normal"
            disabled={pending}
            onClick={() => onChoose(model.tag)}
          >
            <span className="font-medium">
              {model.label}: {model.installed ? "installed, use it" : `download ${model.download_gb} GB and use it`}
            </span>
            <span className="text-xs font-normal opacity-80">
              {model.about} {model.fit.reason}
            </span>
          </Button>
        ))}
      {others.length > 0 && (
        <>
          <p className="text-xs text-muted-foreground">Other models you have in Ollama:</p>
          <div className="flex flex-wrap gap-2">
            {others.slice(0, 8).map((model) => (
              <Button
                key={model}
                size="sm"
                variant={model === detect.ollama.recommended ? "default" : "outline"}
                className="font-mono"
                disabled={pending}
                onClick={() => onChoose(model)}
              >
                {model}
              </Button>
            ))}
          </div>
        </>
      )}
    </div>
  )
}

function Downloading({ download }: { download: ModelDownload }) {
  const stop = useStopModelDownload()
  const percent = download.total > 0 ? Math.min(100, (download.completed / download.total) * 100) : 0
  const amount =
    download.total > 0 ? `${(download.completed / GB).toFixed(1)} of ${(download.total / GB).toFixed(1)} GB` : "starting"
  const stopping = download.state === "stopping"
  return (
    <Panel badge={stopping ? "Stopping" : "Downloading"}>
      <p className="text-sm">
        <span className="font-mono">{download.model}</span>: {amount}
        {percent >= 100 && !stopping && ", checking the file"}
      </p>
      <div
        role="progressbar"
        aria-label={`Download of ${download.model}`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(percent)}
        className="h-2 w-full overflow-hidden rounded-full bg-border"
      >
        <div className="h-full rounded-full bg-primary transition-[width]" style={{ width: `${percent}%` }} />
      </div>
      <p className="text-xs text-muted-foreground">
        The model is used as soon as it is here. You can close this page; the download goes on while YBM runs.
      </p>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Replays />
        <Button size="sm" variant="outline" disabled={stopping || stop.isPending} onClick={() => stop.mutate()}>
          Stop
        </Button>
      </div>
    </Panel>
  )
}

/** Something to look at while a download or an installation goes on. */
function Replays() {
  return (
    <a href="/admin/replay/index.html" target="_blank" rel="noreferrer" className="text-sm underline underline-offset-4">
      Meanwhile, watch three recorded tasks
    </a>
  )
}
