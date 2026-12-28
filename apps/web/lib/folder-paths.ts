import type { FolderTreeNode } from '@/types'

/**
 * Where each folder below `fromId` sits, as the Flatten Folders view labels an
 * asset: the folder names from just under `fromId` down to it, joined with
 * " / ". `fromId` null starts at the project root. Folders outside that branch
 * are left out, and `fromId` itself has no entry: its assets need no label.
 */
export function folderPathsBelow(
  tree: FolderTreeNode[],
  fromId: string | null,
): Record<string, string> {
  const paths: Record<string, string> = {}

  function walk(nodes: FolderTreeNode[], prefix: string) {
    for (const node of nodes) {
      const path = prefix ? `${prefix} / ${node.name}` : node.name
      paths[node.id] = path
      walk(node.children, path)
    }
  }

  function find(nodes: FolderTreeNode[]): FolderTreeNode | null {
    for (const node of nodes) {
      if (node.id === fromId) return node
      const found = find(node.children)
      if (found) return found
    }
    return null
  }

  if (fromId === null) {
    walk(tree, '')
  } else {
    const start = find(tree)
    if (start) walk(start.children, '')
  }
  return paths
}
