import { useEffect, useRef, useState } from 'react'
import { api, type RemakeOut, type Upload } from './api'
import { Icon } from './Icon'
import { OpenShots, SwapSteps } from './Swap'

const VIDEO = ['video/mp4', 'video/quicktime', 'video/webm']
const MAX_BYTES = 200 * 1024 * 1024

const clock = (t: number) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, '0')}`

/** A video the user made or may reuse, read into shots: its cuts become the shots, every hand-off a cut. Nothing
 *  renders here; "Open as sequence" only fills the form. */
export function RemakeDialog({ shotsInForm, onOpen, onClose }: { shotsInForm: number; onOpen: (shots: Upload[]) => void; onClose: () => void }) {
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
  const [last, setLast] = useState<RemakeOut | null>(null)  // the newest video with swaps, to go back to
  const [deleting, setDeleting] = useState(false)
  useEffect(() => {
    shown.current = true
    dialog.current?.showModal()
    api.swaps().then(async ({ swaps }) => {
      const newest = swaps.at(-1)
      if (newest) {
        const out = await api.getRemake(newest.remake_id)
        if (shown.current) setLast(out)
      }
    }).catch(() => {})  // only an offer
    return () => {
      shown.current = false  // Cancel only closes: the server still finishes, and its answer is dropped
    }
  }, [])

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
      setLast(null)
      setFile(null)
      forget()
    } catch (e) {
      setError((e as Error).message)
      setDeleting(false)
    }
  }
  const kept = draft ? draft.beats.filter((_, i) => keep[i]).map((b) => b.shot) : []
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
            {last && !reading && (
              <div className="remake-actions">
                <button className="btn btn-quiet" onClick={() => resume(last)}>Back to your last swaps</button>
                <span className="get-note">A video with {last.beats.length} shots.</span>
              </div>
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
            <OpenShots key={keep.join()} inForm={shotsInForm} count={kept.length} build={() => Promise.resolve(kept)} onOpen={onOpen}>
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
          <SwapSteps key={draft.id} hidden={!swapping} remake={draft} keep={keep} start={swap} shotsInForm={shotsInForm} onOpen={onOpen}
            onBack={() => setSwapping(false)} />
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
