import { useEffect, useRef, useState } from 'react'
import { api, type RemakeOut, type Swap, type Upload } from './api'
import { Icon } from './Icon'
import { OpenShots, SwapSteps } from './Swap'

const VIDEO = ['video/mp4', 'video/quicktime', 'video/webm']
const MAX_BYTES = 200 * 1024 * 1024

const clock = (t: number) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, '0')}`

type Past = { remake: RemakeOut; swaps: Swap[] }  // a video with swaps, to go back to

/** Every video that has swaps, the one swapped last first. */
async function pastSwaps(): Promise<Past[]> {
  const by = new Map<string, Swap[]>()
  for (const s of (await api.swaps()).swaps) by.set(s.remake_id, [...(by.get(s.remake_id) ?? []), s])
  const newest = (list: Swap[]) => Math.max(...list.map((s) => s.created_at))
  const all = [...by].sort(([, a], [, b]) => newest(b) - newest(a))
  const found = await Promise.allSettled(all.map(async ([id, swaps]) => ({ remake: await api.getRemake(id), swaps })))
  return found.flatMap((f) => (f.status === 'fulfilled' ? [f.value] : []))
}

/** Which shots have swaps, how they stand, and when the last one was queued: what tells two videos apart. */
function summary(swaps: Swap[]) {
  const shots = [...new Set(swaps.map((s) => s.shot))].sort((a, b) => a - b)
  const running = swaps.filter((s) => s.status === 'queued' || s.status === 'running').length
  const done = swaps.filter((s) => s.status === 'succeeded').length
  const other = swaps.length - running - done
  const when = new Date(Math.max(...swaps.map((s) => s.created_at)) * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
  return [`Shot${shots.length === 1 ? '' : 's'} ${shots.join(', ')}`, running && `${running} running`, done && `${done} done`, other && `${other} not finished`, when]
    .filter(Boolean).join(' · ')
}

/** A video the user made or may reuse, read into shots: its cuts become the shots, every hand-off a cut. Nothing
 *  renders here; "Open as sequence" only fills the form. */
export function RemakeDialog({ shotsInForm, held, onOpen, onClose }: {
  shotsInForm: number; held: string[]; onOpen: (shots: Upload[]) => void; onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const shown = useRef(true)
  const [file, setFile] = useState<File | null>(null)
  const [footage, setFootage] = useState(false)
  const [over, setOver] = useState(false)
  const [reading, setReading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [draft, setDraft] = useState<RemakeOut | null>(null)
  const [keep, setKeep] = useState<boolean[]>([])
  // the person swap: `swap` once entered (it stays mounted, so Back loses nothing), `swapping` while it shows
  const [swap, setSwap] = useState<'who' | 'results' | null>(null)
  const [swapping, setSwapping] = useState(false)
  const [chosen, setChosen] = useState<Record<number, string>>({})  // shot -> the swap kept for it
  const [past, setPast] = useState<Past[]>([])
  const first = !draft
  const [deleting, setDeleting] = useState(false)
  useEffect(() => {
    shown.current = true
    dialog.current?.showModal()
    return () => {
      shown.current = false  // Cancel only closes: the server still finishes, and its answer is dropped
    }
  }, [])
  useEffect(() => {  // asked again each time the first screen comes back: swaps may have been queued or deleted
    if (!first) return
    let stale = false
    pastSwaps().then((list) => {
      if (!stale) setPast(list)
    }).catch(() => {})  // only an offer
    return () => { stale = true }
  }, [first])

  const pick = (f: File | undefined) => {
    setError(null)
    if (!f) return
    if (!VIDEO.includes(f.type)) return setError('A reference is a video: mp4, mov or webm.')
    if (f.size > MAX_BYTES) return setError('That video is larger than 200 MB.')
    setFile(f)
  }
  const read = async () => {
    if (!file) return
    setError(null)
    setReading(true)
    try {
      const out = await api.remake(file, footage)
      if (!shown.current) return
      show(out)
    } catch (e) {
      if (shown.current) setError((e as Error).message)
    } finally {
      if (shown.current) setReading(false)
    }
  }
  const show = (out: RemakeOut) => {
    setDraft(out)
    setKeep(out.beats.map(() => true))
    setChosen({})
  }
  const forget = () => {
    setDraft(null)
    setSwap(null)
    setSwapping(false)
    setDeleting(false)
    setError(null)
  }
  const resume = (out: RemakeOut) => {
    setFile(null)
    setFootage(true)
    show(out)
    setSwap('results')
    setSwapping(true)
  }
  const remove = async (id: string) => {
    setError(null)
    try {
      await api.deleteRemake(id)
      setPast((list) => list.filter((p) => p.remake.id !== id))
      setFile(null)
      forget()
    } catch (e) {
      setError((e as Error).message)
      setDeleting(false)
    }
  }
  const count = draft ? draft.beats.filter((_, i) => keep[i]).length : 0
  // both "Open as sequence" buttons: a checked shot gives its kept swap, or else itself
  const build = () => Promise.all((draft?.beats ?? []).flatMap((b, i) =>
    keep[i] ? [chosen[i + 1] ? api.useSwap(chosen[i + 1]) : Promise.resolve(b.shot)] : []))
  const swappable = !!draft?.footage && !!draft.shots?.some((s) => s.swappable)

  return (
    <dialog ref={dialog} className="glb models-dialog remake-dialog" onClose={onClose} aria-label="Start from a video">
      <header className="glb-head">
        <span className="chip sock-image">Start from a video</span>
        <span className="glb-file">{draft ? `${draft.beats.length} shots from ${file?.name ?? 'your last video'}` : file?.name ?? 'Its cuts become your shots'}</span>
        <button className="btn-icon btn-xs" onClick={onClose} aria-label="Close"><Icon name="close" /></button>
      </header>
      <div className="models-body">
        {!draft ? (
          <>
            <div
              className={`remake-drop${over ? ' is-over' : ''}`}
              onDragOver={(e) => {
                e.preventDefault()
                setOver(true)
              }}
              onDragLeave={() => setOver(false)}
              onDrop={(e) => {
                e.preventDefault()
                setOver(false)
                pick(e.dataTransfer.files?.[0])
              }}
            >
              <button className="btn btn-quiet" disabled={reading} onClick={() => input.current?.click()}>
                <Icon name="plus" /> {file ? 'Choose another video' : 'Choose a video'}
              </button>
              <span className="slot-hint">or drop it here · mp4, mov or webm · up to 3 min, 200 MB</span>
              <input ref={input} type="file" accept={VIDEO.join(',')} className="visually-hidden" tabIndex={-1} aria-label="Choose a video"
                onChange={(e) => {
                  pick(e.target.files?.[0])
                  e.target.value = ''
                }} />
            </div>
            <fieldset className="remake-mode" disabled={reading}>
              <legend className="visually-hidden">Shots</legend>
              <label><input type="radio" name="remake-mode" checked={!footage} onChange={() => setFootage(false)} /> Re-create with stills</label>
              <label><input type="radio" name="remake-mode" checked={footage} onChange={() => setFootage(true)} /> Use the video's own footage</label>
            </fieldset>
            <p className="get-note">Use a video you made or have permission to reuse.</p>
            {reading ? (
              <div className="shot-orbit" aria-live="polite">
                <span>Reading the video…</span>
                <button className="btn btn-quiet" onClick={onClose}>Cancel</button>
              </div>
            ) : (
              <button className="btn" disabled={!file} onClick={read}>Find its shots</button>
            )}
            {past.length > 0 && !reading && (
              <>
                <p className="get-note">Back to your swaps:</p>
                <ul className="swap-past">
                  {past.map((p) => (
                    <li key={p.remake.id}>
                      <button className="btn btn-quiet" onClick={() => resume(p.remake)}>
                        <img src={p.remake.beats[0]?.url} alt="" />
                        <span>{summary(p.swaps)}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </>
        ) : !swapping ? (
          <>
            <p className="get-note">
              {draft.found - 1} cut{draft.found === 2 ? '' : 's'} found in {draft.source.duration.toFixed(1)} s, so {draft.found} shots.
              {' '}Each shot runs from one cut to the next{draft.footage ? '' : '; a still stands for the whole shot'}.
            </p>
            {draft.notes.map((n) => <p key={n} className="get-note">{n}</p>)}
            <ul className="remake-beats">
              {draft.beats.map((b, i) => (
                <li key={b.url}>
                  <label className={keep[i] ? '' : 'is-off'}>
                    <img src={b.url} alt="" />
                    <span>
                      <input type="checkbox" checked={keep[i]} onChange={(e) => setKeep(keep.map((k, j) => (j === i ? e.target.checked : k)))} />
                      Shot {i + 1}
                    </span>
                    <small>{clock(b.start)}-{clock(b.end)} · {(b.end - b.start).toFixed(1)} s{b.shot.clip ? ' · clip' : ''}</small>
                  </label>
                </li>
              ))}
            </ul>
            <p className="get-note">Every hand-off is a cut. Turn the ones you want into effects in the form; nothing renders yet.</p>
            <OpenShots key={keep.join()} inForm={shotsInForm} count={count} build={build} onOpen={onOpen}>
              {swappable && (
                <button className="btn btn-quiet" onClick={() => {
                  setSwap(swap ?? 'who')
                  setSwapping(true)
                }}>Swap the person</button>
              )}
              <button className="btn btn-quiet" onClick={forget}>Back</button>
            </OpenShots>
          </>
        ) : null}
        {draft && swap && (
          <SwapSteps key={draft.id} hidden={!swapping} remake={draft} keep={keep} start={swap} shotsInForm={shotsInForm} held={held}
            chosen={chosen} onChoose={(shot, id) => setChosen(({ [shot]: old, ...rest }) => (old === id ? rest : { ...rest, [shot]: id }))}
            build={build} onOpen={onOpen} onBack={() => setSwapping(false)} />
        )}
        {draft && swappable && (deleting ? (
          <div className="remake-replace" role="alert">
            <span>Delete the video, its draft and every swap? Sequences already made keep their clips; shots in the form that are not in a sequence yet are lost.</span>
            <button className="btn" onClick={() => remove(draft.id)}>Delete</button>
            <button className="btn btn-quiet" autoFocus onClick={() => setDeleting(false)}>Keep them</button>
          </div>
        ) : (
          <button className="btn btn-quiet swap-delete" onClick={() => setDeleting(true)}><Icon name="trash" /> Delete this video and its swaps</button>
        ))}
        {error && <p className="error" role="alert">{error}</p>}
      </div>
    </dialog>
  )
}
