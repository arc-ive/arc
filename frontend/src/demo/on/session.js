const PERSON = 'arc.demo.person'

export const currentPerson = () => sessionStorage.getItem(PERSON)

export function choosePerson(id) {
  if (id) sessionStorage.setItem(PERSON, id)
  else sessionStorage.removeItem(PERSON)
  // The company the last person had open means nothing to the next one.
  sessionStorage.removeItem('arc.tenantId')
}

export const REFUSED_EVENT = 'arc:demo-refused'
export const READ_ONLY_MESSAGE = 'This demo is read-only. Nothing was changed.'
export const UNLISTED_MESSAGE = 'This demo only answers the listed questions.'
export const NO_SEARCH_MESSAGE =
  'Search is not part of this recording. Open a document from the list instead.'
