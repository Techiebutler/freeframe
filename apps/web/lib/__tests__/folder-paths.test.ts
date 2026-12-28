import { describe, expect, it } from 'vitest'
import { folderPathsBelow } from '../folder-paths'
import type { FolderTreeNode } from '@/types'

function node(id: string, name: string, children: FolderTreeNode[] = []): FolderTreeNode {
  return { id, name, parent_id: null, item_count: 0, children }
}

const tree = [
  node('shots', 'Shots', [node('day1', 'Day 1', [node('takes', 'Takes')])]),
  node('other', 'Other'),
]

describe('folderPathsBelow', () => {
  it('labels every folder from the project root', () => {
    expect(folderPathsBelow(tree, null)).toEqual({
      shots: 'Shots',
      day1: 'Shots / Day 1',
      takes: 'Shots / Day 1 / Takes',
      other: 'Other',
    })
  })

  it('labels the folders below a folder relative to it, and not the folder itself', () => {
    expect(folderPathsBelow(tree, 'shots')).toEqual({
      day1: 'Day 1',
      takes: 'Day 1 / Takes',
    })
  })

  it('labels nothing for a folder that is not in the tree', () => {
    expect(folderPathsBelow(tree, 'gone')).toEqual({})
  })
})
