import { apiRequest } from "@/lib/api"

/** Super admin only: who used the conversation agents, when, and at what estimated cost (never the content). */
export type AgentKey = "ennoscholar" | "ennoamelioration"
export type UsageRun = { at: number; status: string; cost_usd: number }
export type UsageUser = { id: number; full_name: string; email: string }
export type UsageConversation = {
  id: string
  owner: number
  title: string
  mode: string
  created: number
  updated: number
  runs: UsageRun[]
  user: UsageUser | null
}
export type AgentUsage = { agent: AgentKey; conversations: UsageConversation[] }

const PATHS: Record<AgentKey, string> = {
  ennoscholar: "/scholar-v66/admin/usage",
  ennoamelioration: "/amelioration-v2/admin/usage",
}

export const getAgentUsage = (agent: AgentKey) => apiRequest<AgentUsage>(PATHS[agent], { cache: "no-store" })
