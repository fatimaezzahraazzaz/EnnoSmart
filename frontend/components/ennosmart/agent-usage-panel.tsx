"use client"

import { useEffect, useMemo, useState } from "react"
import { BookOpen, PenLine, RefreshCw } from "lucide-react"

import { getAgentUsage, type AgentKey, type AgentUsage, type UsageConversation, type UsageRun } from "@/lib/agent-usage"

/** Super admin dashboard: who used EnnoScholar and EnnoAmélioration, and when. */
const AGENTS: { key: AgentKey; label: string; icon: typeof BookOpen }[] = [
  { key: "ennoscholar", label: "EnnoScholar", icon: BookOpen },
  { key: "ennoamelioration", label: "EnnoAmélioration", icon: PenLine },
]
const PERIODS = [
  { days: 7, label: "7 jours" },
  { days: 30, label: "30 jours" },
  { days: 0, label: "Tout" },
]
const MODES: Record<string, string> = { amelioration: "Amélioration", expert: "Expert", diag: "Diagnostic", libre: "Libre" }
const LABELS = Object.fromEntries(AGENTS.map(a => [a.key, a.label])) as Record<AgentKey, string>

type Row = UsageConversation & { agent: AgentKey; recent: UsageRun[]; last: number }

const when = (seconds: number) =>
  new Date(seconds * 1000).toLocaleString("fr-FR", { day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit" })
const money = (usd: number) => `${usd.toFixed(2).replace(".", ",")} $`
const who = (c: UsageConversation) => c.user?.full_name || c.user?.email || `Utilisateur n°${c.owner}`
const cost = (runs: UsageRun[]) => runs.reduce((sum, r) => sum + (r.cost_usd || 0), 0)
const plural = (n: number, word: string) => `${n} ${word}${n > 1 ? "s" : ""}`

export default function AgentUsagePanel() {
  const [data, setData] = useState<Partial<Record<AgentKey, AgentUsage>>>({})
  const [errors, setErrors] = useState<Partial<Record<AgentKey, string>>>({})
  const [loading, setLoading] = useState(true)
  const [days, setDays] = useState(30)

  async function load() {
    setLoading(true)
    const results = await Promise.allSettled(AGENTS.map(a => getAgentUsage(a.key)))
    const next: Partial<Record<AgentKey, AgentUsage>> = {}
    const failed: Partial<Record<AgentKey, string>> = {}
    results.forEach((result, i) => {
      if (result.status === "fulfilled") next[AGENTS[i].key] = result.value
      else failed[AGENTS[i].key] = result.reason instanceof Error ? result.reason.message : "Données indisponibles."
    })
    setData(next)
    setErrors(failed)
    setLoading(false)
  }

  useEffect(() => { void load() }, [])

  // Each conversation with only its answers in the period; a conversation opened but never used counts too.
  const rows = useMemo<Row[]>(() => {
    const since = days ? Date.now() / 1000 - days * 86_400 : 0
    return AGENTS.flatMap(a => (data[a.key]?.conversations || []).map(c => {
      const recent = c.runs.filter(r => r.at >= since)
      return { ...c, agent: a.key, recent, last: Math.max(c.created, ...recent.map(r => r.at)) }
    })).filter(c => c.recent.length > 0 || c.created >= since).sort((a, b) => b.last - a.last)
  }, [data, days])

  const users = useMemo(() => {
    const byUser = new Map<number, { name: string; email: string; last: number; cost: number; agents: Partial<Record<AgentKey, { conversations: number; questions: number; last: number }>> }>()
    for (const row of rows) {
      const entry = byUser.get(row.owner) || { name: who(row), email: row.user?.email || "", last: 0, cost: 0, agents: {} }
      const agent = entry.agents[row.agent] || { conversations: 0, questions: 0, last: 0 }
      agent.conversations += 1
      agent.questions += row.recent.length
      agent.last = Math.max(agent.last, row.last)
      entry.agents[row.agent] = agent
      entry.last = Math.max(entry.last, row.last)
      entry.cost += cost(row.recent)
      byUser.set(row.owner, entry)
    }
    return [...byUser.values()].sort((a, b) => b.last - a.last)
  }, [rows])

  return (
    <section className="rounded-[22px] border border-slate-200/80 bg-white/95 px-5 py-5 shadow-[0_10px_34px_rgba(43,30,77,.045)] sm:px-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-[15px] font-bold text-slate-900">Utilisation des agents</h2>
          <p className="mt-1 text-xs text-slate-500">EnnoScholar et EnnoAmélioration : qui les utilise et quand. Visible seulement par le super admin ; le contenu des conversations n’est pas affiché.</p>
        </div>
        <div className="flex items-center gap-1.5">
          {PERIODS.map(p => (
            <button key={p.days} type="button" aria-pressed={days === p.days} onClick={() => setDays(p.days)}
              className={`rounded-full border px-3 py-1 text-xs font-medium ${days === p.days ? "border-[#48218f] bg-[#48218f] text-white" : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"}`}>
              {p.label}
            </button>
          ))}
          <button type="button" onClick={() => void load()} disabled={loading} aria-label="Actualiser l’utilisation des agents"
            className="ml-1 rounded-full border border-slate-200 bg-white p-1.5 text-slate-600 hover:bg-slate-50 disabled:opacity-50">
            <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      <div className="mt-4 grid gap-3 md:grid-cols-2">
        {AGENTS.map(a => {
          const mine = rows.filter(r => r.agent === a.key)
          const all = data[a.key]?.conversations || []
          const lastRun = all.flatMap(c => c.runs.map(r => ({ at: r.at, c }))).sort((x, y) => y.at - x.at)[0]
          const Icon = a.icon
          return (
            <div key={a.key} className="rounded-2xl border border-slate-200 bg-slate-50/60 p-4">
              <p className="flex items-center gap-2 text-sm font-semibold text-slate-800"><Icon className="size-4 text-[#48218f]" />{a.label}</p>
              {errors[a.key] ? <p className="mt-2 text-sm text-amber-700">Données indisponibles : {errors[a.key]}</p>
                : loading && !data[a.key] ? <p className="mt-2 text-sm text-slate-500">Chargement…</p>
                : <>
                  <p className="mt-2 text-2xl font-bold text-slate-900">{plural(mine.length, "conversation")}</p>
                  <p className="text-xs text-slate-500">
                    {plural(new Set(mine.map(r => r.owner)).size, "utilisateur")} · {plural(mine.reduce((n, r) => n + r.recent.length, 0), "question")} · {money(mine.reduce((n, r) => n + cost(r.recent), 0))} estimés
                  </p>
                  <p className="mt-2 text-xs text-slate-600">
                    {lastRun ? <>Dernière utilisation : <strong>{when(lastRun.at)}</strong> par {who(lastRun.c)}</> : "Jamais utilisé."}
                  </p>
                </>}
            </div>
          )
        })}
      </div>

      {!loading && rows.length === 0 && <p className="mt-4 text-sm text-slate-500">Aucune utilisation sur cette période.</p>}

      {users.length > 0 && (
        <div className="mt-5">
          <h3 className="text-sm font-semibold text-slate-800">Par utilisateur</h3>
          <div className="mt-2 overflow-x-auto">
            <table className="w-full min-w-[560px] text-left text-sm">
              <thead className="text-xs text-slate-500">
                <tr><th className="py-1.5 pr-3 font-medium">Utilisateur</th>{AGENTS.map(a => <th key={a.key} className="py-1.5 pr-3 font-medium">{a.label}</th>)}<th className="py-1.5 text-right font-medium">Coût estimé</th></tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {users.map(u => (
                  <tr key={u.name + u.email}>
                    <td className="py-2 pr-3"><p className="font-medium text-slate-800">{u.name}</p>{u.email && u.email !== u.name && <p className="text-xs text-slate-500">{u.email}</p>}</td>
                    {AGENTS.map(a => {
                      const agent = u.agents[a.key]
                      return <td key={a.key} className="py-2 pr-3 text-slate-700">{agent
                        ? <><p>{plural(agent.conversations, "conversation")} · {plural(agent.questions, "question")}</p><p className="text-xs text-slate-500">dernière : {when(agent.last)}</p></>
                        : <span className="text-slate-400">—</span>}</td>
                    })}
                    <td className="py-2 text-right text-slate-700">{money(u.cost)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {rows.length > 0 && (
        <div className="mt-5">
          <h3 className="text-sm font-semibold text-slate-800">Activité récente</h3>
          <div className="mt-2 overflow-x-auto">
            <table className="w-full min-w-[640px] text-left text-sm">
              <thead className="text-xs text-slate-500">
                <tr><th className="py-1.5 pr-3 font-medium">Dernière activité</th><th className="py-1.5 pr-3 font-medium">Agent</th><th className="py-1.5 pr-3 font-medium">Utilisateur</th><th className="py-1.5 pr-3 font-medium">Conversation</th><th className="py-1.5 pr-3 text-right font-medium">Questions</th><th className="py-1.5 text-right font-medium">Coût</th></tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {rows.slice(0, 15).map(r => (
                  <tr key={r.agent + r.id}>
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-600">{when(r.last)}</td>
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-700">{LABELS[r.agent]}{MODES[r.mode] && <span className="ml-1 text-xs text-slate-500">· {MODES[r.mode]}</span>}</td>
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-700">{who(r)}</td>
                    <td className="max-w-[280px] truncate py-2 pr-3 text-slate-600" title={r.title}>{r.title}</td>
                    <td className="py-2 pr-3 text-right text-slate-700">{r.recent.length}</td>
                    <td className="py-2 text-right text-slate-700">{money(cost(r.recent))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  )
}
