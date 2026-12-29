import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { api, subscribe, type RemakeOut, type Swap, type SwapList, type Upload } from './api'
import { Icon } from './Icon'

const PHOTO = ['image/png', 'image/jpeg', 'image/webp']
type Point = [number, number] | null
type Choice = { include: boolean; point: Point; recover: boolean }
type Size = { width: number; height: number }
type Area = [number, number, number, number]  // x, y, w, h in the video's pixels

const inside = ([x, y]: [number, number], [ax, ay, aw, ah]: Area) => x >= ax && x < ax + aw && y >= ay && y < ay + ah
const seenAt = (remake: RemakeOut, tier: string): Area => remake.seen?.[tier] ?? [0, 0, remake.source.width, remake.source.height]

const busyNow = (s: Swap) => s.status === 'queued' || s.status === 'running'
const newer = (list: Swap[], s: Swap) => {
  const old = list.find((x) => x.id === s.id)
  return old && old.updated_at > s.updated_at ? list : [...list.filter((x) => x.id !== s.id), s]
}

/** "Open as sequence", asking first when the form has shots. `build` answers the shots to put there. */
export function OpenShots({ inForm, count, build, onOpen, children }: {
  inForm: number; count: number; build: () => Promise<Upload[]>; onOpen: (shots: Upload[]) => void; children?: ReactNode
}) {
  const [replacing, setReplacing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const shown = useRef(true)
  useEffect(() => {
    shown.current = true
    return () => { shown.current = false }
  }, [])
  const open = async () => {
    if (inForm > 0 && !replacing) return setReplacing(true)
    setError(null)
    setBusy(true)
    try {
      const shots = await build()
      if (shown.current) onOpen(shots)
    } catch (e) {
      if (shown.current) setError((e as Error).message)
    } finally {
      if (shown.current) setBusy(false)
    }
  }
  return (
    <>
      {replacing ? (
        <div className="remake-replace" role="alert">
          <span>This replaces the {inForm} shot{inForm === 1 ? '' : 's'} in the form.</span>
          <button className="btn" disabled={busy} onClick={open}>Replace</button>
          <button className="btn btn-quiet" disabled={busy} onClick={() => setReplacing(false)}>Keep mine</button>
        </div>
      ) : (
        <div className="remake-actions">
          <button className="btn" disabled={count < 2 || busy} onClick={open}>Open as sequence</button>
          {count < 2 && <span className="get-note">A sequence needs at least 2 shots.</span>}
          {children}
        </div>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}

/** The shot's first frame: a click says which person to replace, in the video's own pixels. By keyboard, Enter marks
 *  the middle and the arrows move the mark. No mark: the largest person. What the model does not see (`area` is what
 *  it does) is shaded and takes no mark. */
function Picker({ url, shot, size, area, point, onPoint }: {
  url: string; shot: number; size: Size; area: Area; point: Point; onPoint: (p: Point) => void
}) {
  const { width, height } = size
  const [ax, ay, aw, ah] = area
  const [outside, setOutside] = useState(false)
  const mark = (p: Point) => {
    setOutside(false)
    onPoint(p)
  }
  const at = (x: number, y: number) => mark([Math.round(Math.min(Math.max(x, ax), ax + aw - 1)), Math.round(Math.min(Math.max(y, ay), ay + ah - 1))])
  return (
    <>
      <button type="button" className="swap-pick" style={{ aspectRatio: `${width} / ${height}`, width: `min(100%, ${(40 * width) / height}vh)` }}
        aria-label={`Shot ${shot}: choose the person to replace. Click them, or press Enter and move the mark with the arrow keys.`}
        onClick={(e) => {
          if (e.detail === 0) return point ? undefined : at(width / 2, height / 2)  // from the keyboard
          const box = e.currentTarget.getBoundingClientRect()
          const x = ((e.clientX - box.left) / box.width) * width
          const y = ((e.clientY - box.top) / box.height) * height
          if (!inside([x, y], area)) return setOutside(true)
          at(x, y)
        }}
        onKeyDown={(e) => {
          if (e.key === 'Delete' || e.key === 'Backspace') return mark(null)
          const move = ({ ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] } as Record<string, number[]>)[e.key]
          if (!move) return
          e.preventDefault()
          const [x, y] = point ?? [width / 2, height / 2]
          const step = e.shiftKey ? 0.1 : 0.02
          at(x + move[0] * step * width, y + move[1] * step * height)
        }}>
        <img src={url} alt="" />
        {(aw < width || ah < height) && (
          <span className="swap-seen" style={{ left: `${(ax / width) * 100}%`, top: `${(ay / height) * 100}%`, width: `${(aw / width) * 100}%`, height: `${(ah / height) * 100}%` }} />
        )}
        {point && <span className="swap-marker" style={{ left: `${(point[0] / width) * 100}%`, top: `${(point[1] / height) * 100}%` }} />}
      </button>
      <div className="remake-actions">
        <span className="get-note" aria-live="polite">
          {outside ? 'This part of the frame is outside what the model sees.' : point ? `The person at ${Math.round((point[0] / width) * 100)}% across, ${Math.round((point[1] / height) * 100)}% down is replaced.` : 'No click: the largest person is replaced.'}
        </span>
        {point && <button type="button" className="btn btn-quiet btn-sm" onClick={() => mark(null)}>Clear the click</button>}
      </div>
    </>
  )
}

/** One run of one shot: progress, then the result beside the original. */
function Take({ take, original, picture, size, area, kept, leftOut, onKeep, onRun, onCancel }: {
  take: Swap; original?: string; picture: string; size: Size; area: Area; kept: boolean; leftOut: boolean
  onKeep: () => void; onRun: (point: Point) => void; onCancel: () => void
}) {
  const before = useRef<HTMLVideoElement>(null)
  const after = useRef<HTMLVideoElement>(null)
  const [playing, setPlaying] = useState(false)
  const [picking, setPicking] = useState(false)
  const [point, setPoint] = useState<Point>(take.point)
  const busy = busyNow(take)
  const done = take.status === 'succeeded' && !!take.url
  const ratio = { aspectRatio: `${size.width} / ${size.height}` }
  const videos = () => [before.current, after.current].filter((v): v is HTMLVideoElement => !!v)
  const sync = () => setPlaying(videos().some((v) => !v.paused))  // whoever paused them, the button says so
  const play = () => {
    if (playing) videos().forEach((v) => v.pause())
    else videos().forEach((v) => {
      v.currentTime = 0
      v.play().catch(sync)
    })
  }
  const state = take.status === 'queued' ? 'Queued' : take.status === 'running'
    ? take.progress > 0 ? `Swapping · ${Math.round(take.progress * 100)}%` : 'Swapping · loading the models'
    : done ? 'Done' : take.status === 'cancelled' ? 'Cancelled' : take.status === 'interrupted' ? 'Interrupted' : 'Failed'
  return (
    <li className={`swap-item${kept ? ' is-kept' : ''}`}>
      <strong>Shot {take.shot}</strong>
      <div className="swap-pair">
        <figure>
          <video ref={before} src={original} poster={picture} style={ratio} muted playsInline preload="metadata" onPlay={sync} onPause={sync} aria-label={`Shot ${take.shot}, original`} />
          <figcaption>Original</figcaption>
        </figure>
        <figure>
          {done ? (
            <video ref={after} src={take.url!} style={ratio} playsInline preload="metadata" onPlay={sync} onPause={sync} aria-label={`Shot ${take.shot}, new person`} />
          ) : (
            <div className="swap-wait" style={ratio}>{state}</div>
          )}
          <figcaption>New person</figcaption>
        </figure>
      </div>
      <div className="shot-orbit" aria-live="polite">
        <span>{state}</span>
        {busy && <span className="bar" style={{ ['--p' as string]: take.progress }} />}
        {busy && <button className="btn btn-quiet btn-sm" aria-label={`Cancel the swap of shot ${take.shot}`} onClick={onCancel}>Cancel</button>}
      </div>
      {take.error && <p className="error">{take.error}</p>}
      {take.notes.map((n) => <p key={n} className="get-note">{n}</p>)}
      {kept && leftOut && <p className="get-note">Shot {take.shot} is unchecked in the first list, so it is left out.</p>}
      {!busy && (
        <div className="remake-actions">
          {done && <button className="btn btn-quiet btn-sm" aria-label={`${playing ? 'Pause' : 'Play'} both videos of shot ${take.shot}`} onClick={play}>{playing ? 'Pause both' : 'Play both'}</button>}
          {done && <button className="btn btn-quiet btn-sm" aria-pressed={kept} aria-label={`Keep this swap of shot ${take.shot}`} onClick={onKeep}>{kept ? 'Kept' : 'Keep'}</button>}
          <button className="btn btn-quiet btn-sm" aria-label={`Run shot ${take.shot} again with a new seed`} onClick={() => onRun(take.point)}>Run again</button>
          <button className="btn btn-quiet btn-sm" aria-expanded={picking} aria-label={`Choose the person again in shot ${take.shot}`} onClick={() => setPicking(!picking)}>New click</button>
        </div>
      )}
      {!busy && picking && (
        <>
          <Picker url={picture} shot={take.shot} size={size} area={area} point={point} onPoint={setPoint} />
          <button className="btn btn-sm" onClick={() => {
            setPicking(false)
            onRun(point)
          }}>Run with this choice</button>
        </>
      )}
    </li>
  )
}

/** The person swap of a footage remake: who, which shots, then the results. Closing never cancels a run. */
export function SwapSteps({ hidden, remake, keep, start, shotsInForm, held, chosen, onChoose, build, onOpen, onBack }: {
  hidden: boolean; remake: RemakeOut; keep: boolean[]; start: 'who' | 'results'; shotsInForm: number
  held: string[]  // upload ids the forms use now: never deleted from here
  chosen: Record<number, string>; onChoose: (shot: number, id: string) => void  // shot -> the swap kept for it
  build: () => Promise<Upload[]>; onOpen: (shots: Upload[]) => void; onBack: () => void
}) {
  const shots = remake.shots ?? []
  const [step, setStep] = useState<'who' | 'shots' | 'results'>(start)
  const [info, setInfo] = useState<Omit<SwapList, 'swaps'> | null>(null)
  const [swaps, setSwaps] = useState<Swap[]>([])
  const [photo, setPhoto] = useState<Upload | null>(null)
  const [consent, setConsent] = useState(false)
  const [accept, setAccept] = useState(false)
  const [prompt, setPrompt] = useState('')
  const [tier, setTier] = useState('768')
  const [choices, setChoices] = useState<Record<number, Choice>>(() =>
    Object.fromEntries(shots.map((s) => [s.shot, { include: s.swappable, point: null, recover: false }])))
  const [cleared, setCleared] = useState('')  // clicks a change of quality took away
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const input = useRef<HTMLInputElement>(null)
  const top = useRef<HTMLDivElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const heldNow = useRef(held)
  const queued = useRef(new Set<string>())  // photos a swap was queued with, or is being
  const shown = useRef(true)
  const photos = useRef<string[]>([])  // every photo uploaded here: taken back on closing, the server keeps those in use
  const queueing = useRef<Promise<void>>(Promise.resolve())
  const sending = useRef(false)  // a double click on "Run again" must not queue two renders

  const load = useCallback(() => api.swaps(remake.id).then(({ swaps: list, ...rest }) => {
    setInfo(rest)
    setSwaps((prev) => list.reduce(newer, prev))
  }).catch((e) => setError((e as Error).message)), [remake.id])
  useEffect(() => subscribe({ swap: (s) => s.remake_id === remake.id && setSwaps((prev) => newer(prev, s)), open: load }), [remake.id, load])
  useEffect(() => { load() }, [load, step])  // ComfyUI or the licenses may have changed since
  useEffect(() => { heldNow.current = held }, [held])
  const drop = useCallback((id: string) => {  // uploads are named by content: a form may use the same picture
    if (!heldNow.current.includes(id)) api.deleteUpload(id).catch(() => {})
  }, [])
  useEffect(() => {
    shown.current = true
    const sent = photos.current
    const taken = new Set<string>()
    const leave = () => {  // a reload or a closed tab runs no cleanup; keepalive lets the request outlive the page
      for (const id of sent) {
        if (queued.current.has(id) || heldNow.current.includes(id)) continue
        taken.add(id)
        fetch(`/api/uploads/${id}`, { method: 'DELETE', keepalive: true }).catch(() => {})
      }
    }
    const back = (ev: PageTransitionEvent) => {  // shown again from the page cache: the photo `leave` took is gone
      if (!ev.persisted || !taken.size) return
      setPhoto((p) => (p && taken.has(p.id) ? null : p))
      setConsent(false)
      taken.clear()
    }
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', back)
    return () => {
      shown.current = false
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('pageshow', back)
      queueing.current.then(() => sent.splice(0).forEach(drop))
    }
  }, [drop])
  useEffect(() => {
    if (!hidden) top.current?.focus()
    else panel.current?.querySelectorAll('video').forEach((v) => v.pause())  // out of sight, it must not play on
  }, [step, hidden])

  const go = (next: typeof step) => {
    setError(null)
    setStep(next)
  }
  const pickPhoto = async (f: File | undefined) => {
    setError(null)
    if (!f) return
    if (!PHOTO.includes(f.type)) return setError('A photo is a png, jpeg or webp image.')
    setBusy(true)
    try {
      const up = await api.upload(f, 'mid')
      if (!shown.current) return drop(up.id)
      if (photo && photo.id !== up.id) drop(photo.id)
      photos.current.push(up.id)
      setPhoto(up)
      setConsent(false)  // consent is for the person in this photo
    } catch (e) {
      if (shown.current) setError((e as Error).message)
    } finally {
      if (shown.current) setBusy(false)
    }
  }
  const toShots = async () => {
    setError(null)
    try {
      if (info && !info.licenses.accepted) await api.acceptSwapLicenses()
      go('shots')
    } catch (e) {
      setError((e as Error).message)
    }
  }

  const picked = shots.filter((s) => s.swappable && keep[s.shot - 1] && choices[s.shot].include)
  const choose = (shot: number, change: Partial<Choice>) => setChoices((prev) => ({ ...prev, [shot]: { ...prev[shot], ...change } }))
  const changeTier = (next: string) => {  // another quality crops the frame another way
    const area = seenAt(remake, next)
    const gone = shots.filter((s) => {
      const p = choices[s.shot].point
      return p && !inside(p, area)
    }).map((s) => s.shot)
    gone.forEach((shot) => choose(shot, { point: null }))
    setCleared(gone.length ? `Cleared the click in shot ${gone.join(', ')}: it is outside what the model sees at this quality.` : '')
    setTier(next)
  }
  const queue = () => {
    if (!photo) return
    setError(null)
    setBusy(true)
    queued.current.add(photo.id)
    queueing.current = (async () => {
      for (const s of picked) {  // one at a time; the server renders them one at a time too
        const c = choices[s.shot]
        try {
          const made = await api.createSwap({ remake_id: remake.id, shot: s.shot, identity: photo.id, consent, prompt: prompt.trim(), point: c.point, recover: c.recover, tier })
          setSwaps((prev) => newer(prev, made))
          choose(s.shot, { include: false })  // queued: a retry does not send it twice
        } catch (e) {
          setError(`Shot ${s.shot}: ${(e as Error).message}`)
          queued.current.delete(photo.id)  // refused: if no swap has it, leaving the page takes it back
          setBusy(false)
          load()
          return
        }
      }
      setBusy(false)
      setStep('results')
    })()
  }
  const run = async (take: Swap, point: Point) => {
    if (sending.current) return
    sending.current = true
    setError(null)
    try {
      // the same photo, whose consent was given when this shot was first queued
      const made = await api.createSwap({ remake_id: remake.id, shot: take.shot, identity: take.identity, consent: true, prompt: take.prompt, point, recover: take.recover, tier: take.tier })
      setSwaps((prev) => newer(prev, made))
    } catch (e) {
      setError(`Shot ${take.shot}: ${(e as Error).message}`)
    } finally {
      sending.current = false
    }
  }
  const cancel = async (id: string) => {
    try {
      const out = await api.cancelSwap(id)
      setSwaps((prev) => newer(prev, out))
    } catch (e) {
      setError((e as Error).message)
    }
  }

  const beats = remake.beats.filter((_, i) => keep[i])
  const used = remake.beats.filter((_, i) => keep[i] && chosen[i + 1]).length
  const licensed = !!info && (info.licenses.accepted || accept)
  const ready = !!photo && consent && licensed && !info?.unavailable
  const takes = [...swaps].sort((a, b) => a.shot - b.shot || a.created_at - b.created_at)
  const running = swaps.some(busyNow)

  return (
    <div ref={panel} className="swap-steps" hidden={hidden}>
      <div ref={top} tabIndex={-1} className="get-note" aria-live="polite">
        {step === 'who' ? 'Swap the person: who takes their place?' : step === 'shots' ? 'Swap the person: in which shots?' : 'Swap the person: results'}
      </div>
      {info?.unavailable && <p className="error" role="alert">{info.unavailable}</p>}

      {step === 'who' && (
        <>
          <div className="remake-actions">
            {photo && <img className="swap-photo" src={photo.url} alt="The photo of the new person" />}
            <button className="btn btn-quiet" disabled={busy} onClick={() => input.current?.click()}>
              <Icon name="plus" /> {busy ? 'Reading the photo…' : photo ? 'Choose another photo' : 'Choose a photo'}
            </button>
            <input ref={input} type="file" accept={PHOTO.join(',')} className="visually-hidden" tabIndex={-1} aria-label="Choose a photo of the new person"
              onChange={(e) => {
                pickPhoto(e.target.files?.[0])
                e.target.value = ''
              }} />
          </div>
          <p className="get-note">One photo, front or three-quarter, the face clear, wearing what you want. It is used for every shot.</p>
          <p className="get-note">Do not use a photo of a public figure.</p>
          <p className="get-note">ComfyUI keeps its own copies of the photo, the shots and the results in its input and output folders. Deleting here does not remove those.</p>
          <label className="get-accept">
            <input type="checkbox" required checked={consent} onChange={(e) => setConsent(e.target.checked)} />
            <span>I have the consent of the person in this photo</span>
          </label>
          <label className="shot-field">
            <span>Their look in words (optional)</span>
            <textarea rows={2} maxLength={2000} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
          </label>
          <fieldset className="remake-mode">
            <legend className="visually-hidden">Quality</legend>
            <label><input type="radio" name="swap-tier" checked={tier === '768'} onChange={() => changeTier('768')} /> 768</label>
            <label><input type="radio" name="swap-tier" checked={tier === '480'} onChange={() => changeTier('480')} /> 480, a faster preview</label>
            <span className="get-note" aria-live="polite">{cleared}</span>
          </fieldset>
          {info && !info.licenses.accepted && (
            <>
              <ul className="get-licenses">
                {info.licenses.items.map((l) => (
                  <li key={l.name}><a href={l.url} target="_blank" rel="noreferrer">{l.name}</a>{l.note && ` · ${l.note}`}</li>
                ))}
              </ul>
              <label className="get-accept">
                <input type="checkbox" required checked={accept} onChange={(e) => setAccept(e.target.checked)} />
                <span>I have read and accept {info.licenses.items.length > 1 ? 'these licenses' : 'this license'}</span>
              </label>
            </>
          )}
          <div className="remake-actions">
            <button className="btn" disabled={!ready || busy} onClick={toShots}>Choose the shots</button>
            {!ready && !info?.unavailable && <span className="get-note">{!photo ? 'Choose a photo first.' : !consent ? 'Confirm the consent first.' : !info ? 'Checking…' : 'Accept the licenses first.'}</span>}
            {takes.length > 0 && <button className="btn btn-quiet" onClick={() => go('results')}>Results</button>}
            <button className="btn btn-quiet" onClick={onBack}>Back</button>
          </div>
        </>
      )}

      {step === 'shots' && (
        <>
          <p className="get-note">A person who is small or far away, or hidden when the shot starts, may not be replaced well. One person per shot.</p>
          <ul className="swap-list">
            {shots.map((s) => (
              <li key={s.shot} className="swap-item">
                {s.swappable ? (
                  <>
                    <label><input type="checkbox" disabled={!keep[s.shot - 1]} checked={keep[s.shot - 1] && choices[s.shot].include} onChange={(e) => choose(s.shot, { include: e.target.checked })} /> Swap shot {s.shot}</label>
                    {!keep[s.shot - 1] && <p className="get-note">unchecked in the first list</p>}
                    <Picker url={s.url ?? ''} shot={s.shot} size={remake.source} area={seenAt(remake, tier)} point={choices[s.shot].point} onPoint={(point) => choose(s.shot, { point })} />
                    <label><input type="checkbox" checked={choices[s.shot].recover} onChange={(e) => choose(s.shot, { recover: e.target.checked })} /> Only one person in this shot</label>
                  </>
                ) : (
                  <>
                    <strong>Shot {s.shot}</strong>
                    <p className="get-note">Not swappable: {s.why}</p>
                  </>
                )}
              </li>
            ))}
          </ul>
          <div className="remake-actions">
            <button className="btn" disabled={!ready || busy || picked.length === 0} onClick={queue}>
              {busy ? 'Queuing…' : `Swap ${picked.length} shot${picked.length === 1 ? '' : 's'}`}
            </button>
            {takes.length > 0 && <button className="btn btn-quiet" onClick={() => go('results')}>Results</button>}
            <button className="btn btn-quiet" onClick={() => go('who')}>Back</button>
          </div>
        </>
      )}

      {step === 'results' && (
        <>
          {running && <p className="get-note">You can close this: the swaps keep running. Open "Start from a video" again to come back to them.</p>}
          {takes.length === 0 && <p className="get-note">No swaps yet.</p>}
          <ul className="swap-list">
            {takes.map((t) => (
              <Take key={t.id} take={t} size={remake.source} area={seenAt(remake, t.tier)} original={remake.beats[t.shot - 1]?.shot.clip_url} picture={remake.beats[t.shot - 1]?.url ?? ''}
                kept={chosen[t.shot] === t.id} leftOut={!keep[t.shot - 1]}
                onKeep={() => onChoose(t.shot, t.id)}
                onRun={(point) => run(t, point)} onCancel={() => cancel(t.id)} />
            ))}
          </ul>
          <p className="get-note" aria-live="polite">{used} kept swap{used === 1 ? '' : 's'} in the sequence; the other shots are the original.</p>
          <OpenShots key={used} inForm={shotsInForm} count={beats.length} build={build} onOpen={onOpen}>
            <button className="btn btn-quiet" onClick={() => go(photo && consent ? 'shots' : 'who')}>Swap more shots</button>
            <button className="btn btn-quiet" onClick={onBack}>Back</button>
          </OpenShots>
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </div>
  )
}
