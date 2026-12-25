import client from '../client.js'
import { getPage } from '../pages.js'

const base = (tenantId) => `/tenants/${encodeURIComponent(tenantId)}`
const skillUrl = (tenantId, skillId) => `${base(tenantId)}/skills/${encodeURIComponent(skillId)}`
const runUrl = (tenantId, runId) => `${base(tenantId)}/skill-runs/${encodeURIComponent(runId)}`

const data = async (request) => (await request).data

export const listSkills = (tenantId, page) => getPage(`${base(tenantId)}/skills`, page)
export const getSkill = (tenantId, id) => data(client.get(skillUrl(tenantId, id)))
export const createSkill = (tenantId, body) => data(client.post(`${base(tenantId)}/skills`, body))
export const saveDraft = (tenantId, id, body) =>
  data(client.put(`${skillUrl(tenantId, id)}/draft`, body))
export const deleteSkill = (tenantId, id) => data(client.delete(skillUrl(tenantId, id)))
export const setSkillStatus = (tenantId, id, status) =>
  data(client.put(`${skillUrl(tenantId, id)}/status`, { status }))
export const dismissReview = (tenantId, id, note) =>
  data(client.post(`${skillUrl(tenantId, id)}/review/dismiss`, { note }))

export const listSkillVersions = (tenantId, id, page) =>
  getPage(`${skillUrl(tenantId, id)}/versions`, page)
export const publishVersion = (tenantId, id, version, note) =>
  data(client.post(`${skillUrl(tenantId, id)}/versions/${version}/publish`, { note }))
export const rejectVersion = (tenantId, id, version, note) =>
  data(client.post(`${skillUrl(tenantId, id)}/versions/${version}/reject`, { note }))

export const startRun = (tenantId, id, inputs) =>
  data(client.post(`${skillUrl(tenantId, id)}/runs`, { inputs }))
export const listRuns = (tenantId, { skillId, ...page } = {}) =>
  getPage(`${base(tenantId)}/skill-runs`, { ...page, ...(skillId && { skill_id: skillId }) })
export const getRun = (tenantId, runId) => data(client.get(runUrl(tenantId, runId)))
export const resumeRun = (tenantId, runId) => data(client.post(`${runUrl(tenantId, runId)}/resume`))

export const draftFromDocuments = (tenantId, documentIds) =>
  data(client.post(`${base(tenantId)}/skill-extractions`, { document_ids: documentIds }))
export const listConflicts = (tenantId, page) => getPage(`${base(tenantId)}/skill-conflicts`, page)
export const resolveConflict = (tenantId, id, note) =>
  data(client.post(`${base(tenantId)}/skill-conflicts/${encodeURIComponent(id)}/resolve`, { note }))
