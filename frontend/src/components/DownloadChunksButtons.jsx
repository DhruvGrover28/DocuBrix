import React, { useState } from 'react'
import { Download, Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import { fetchDocumentChunks } from '../api/client'
import { Button } from './ui'

function triggerBlobDownload(content, mimeType, downloadName) {
  const blob = new Blob([content], { type: mimeType })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = downloadName
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(url)
}

export default function DownloadChunksButtons({ documentId, filename = 'document' }) {
  const [downloadingFormat, setDownloadingFormat] = useState(null)

  if (!documentId) return null

  const baseName = filename.replace(/\.[^/.]+$/, '') || 'document'

  const handleDownload = async (format) => {
    try {
      setDownloadingFormat(format)
      const data = await fetchDocumentChunks(documentId)
      const chunks = data?.chunks || []
      if (!chunks.length) {
        toast.info('No chunks found for this document.')
        return
      }

      if (format === 'json') {
        triggerBlobDownload(
          JSON.stringify(data, null, 2),
          'application/json;charset=utf-8',
          `${baseName}_chunks.json`
        )
      } else {
        const textBody = chunks
          .map((c) => `=== Chunk #${c.chunk_index} ===\n${c.content}`)
          .join('\n\n')
        triggerBlobDownload(
          textBody,
          'text/plain;charset=utf-8',
          `${baseName}_chunks.txt`
        )
      }
      toast.success(`Downloaded ${chunks.length} chunk${chunks.length === 1 ? '' : 's'} as .${format}`)
    } catch (error) {
      toast.error(error.response?.data?.detail || error.message || 'Failed to download chunks.')
    } finally {
      setDownloadingFormat(null)
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        type="button"
        variant="secondary"
        onClick={() => handleDownload('txt')}
        disabled={downloadingFormat !== null}
        className="h-8 px-3 text-xs"
      >
        {downloadingFormat === 'txt' ? (
          <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
        ) : (
          <Download className="mr-1.5 h-3.5 w-3.5" />
        )}
        Chunks (.txt)
      </Button>
      <Button
        type="button"
        variant="secondary"
        onClick={() => handleDownload('json')}
        disabled={downloadingFormat !== null}
        className="h-8 px-3 text-xs"
      >
        {downloadingFormat === 'json' ? (
          <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
        ) : (
          <Download className="mr-1.5 h-3.5 w-3.5" />
        )}
        Chunks (.json)
      </Button>
    </div>
  )
}
