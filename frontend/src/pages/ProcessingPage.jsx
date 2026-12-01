import React, { useEffect, useRef, useState } from 'react'
import { uploadDocument, saveReview } from '../api/client'
import { Card, CardContent, CardHeader, CardTitle, Button, Input, Textarea, Badge } from '../components/ui'
import {
  Loader2,
  UploadCloud,
  CheckCircle2,
  XCircle,
  Clock,
  FileText,
  RotateCcw,
  Eye,
  X,
  Trash2,
} from 'lucide-react'
import { toast } from 'sonner'
import { cn, safeFloat } from '../lib/utils'
import { categoryColors, statusColors } from '../lib/constants'
import PageHeader from '../components/PageHeader'
import StatCard from '../components/StatCard'
import ClassificationBadge from '../components/ClassificationBadge'
import DownloadChunksButtons from '../components/DownloadChunksButtons'
import { DEMO_PRESETS } from '../data/demoPresets'

const MAX_CONCURRENT_UPLOADS = 3

function makeQueueItem(file) {
  return {
    id: `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2, 8)}`,
    file,
    name: file.name,
    size: file.size || 0,
    stage: 'queued', // 'queued' | 'uploading' | 'analyzing' | 'completed' | 'failed'
    progress: 0,
    result: null,
    error: null,
  }
}

function formatBytes(bytes) {
  if (!bytes) return '0 KB'
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export default function ProcessingPage() {
  const [queue, setQueue] = useState([])
  const [isDragging, setIsDragging] = useState(false)
  const [selectedJobId, setSelectedJobId] = useState(null)
  const [documentResult, setDocumentResult] = useState(null)
  const [manualFields, setManualFields] = useState({})
  const [reviewSaving, setReviewSaving] = useState(false)

  const fileInputRef = useRef(null)
  const queueRef = useRef(queue)
  queueRef.current = queue

  // Smoothly advance progress bars for items currently in the 'analyzing' stage
  useEffect(() => {
    const hasAnalyzing = queue.some((item) => item.stage === 'analyzing')
    if (!hasAnalyzing) return undefined

    const timer = setInterval(() => {
      setQueue((prev) =>
        prev.map((item) => {
          if (item.stage !== 'analyzing') return item
          const step = item.progress < 75 ? 4 : item.progress < 88 ? 2 : 0.6
          const next = Math.min(94, Number((item.progress + step).toFixed(1)))
          return next === item.progress ? item : { ...item, progress: next }
        })
      )
    }, 220)

    return () => clearInterval(timer)
  }, [queue])

  const selectDocumentForInspection = (result, jobId = null) => {
    setDocumentResult(result)
    setSelectedJobId(jobId)
    const fields = result?.extracted_fields || {}
    setManualFields(Object.fromEntries(Object.entries(fields).filter(([key]) => key !== 'document_type')))
  }

  const updateJob = (jobId, patch) => {
    setQueue((prev) => prev.map((item) => (item.id === jobId ? { ...item, ...patch } : item)))
  }

  const runSingleJob = async (job, autoSelectOnFinish = false) => {
    updateJob(job.id, { stage: 'uploading', progress: 8, error: null })

    try {
      const response = await uploadDocument(job.file, (progressEvent) => {
        if (!progressEvent.total) return
        const ratio = progressEvent.loaded / progressEvent.total
        const uploadPct = Math.min(45, Math.max(8, Math.round(ratio * 45)))
        updateJob(job.id, {
          stage: ratio >= 1 ? 'analyzing' : 'uploading',
          progress: ratio >= 1 ? 48 : uploadPct,
        })
      })

      updateJob(job.id, {
        stage: 'completed',
        progress: 100,
        result: response,
        error: null,
      })

      if (autoSelectOnFinish) {
        selectDocumentForInspection(response, job.id)
      }
      return { ok: true, response }
    } catch (error) {
      const message = error.response?.data?.detail || error.message || 'Processing failed.'
      updateJob(job.id, {
        stage: 'failed',
        progress: 100,
        error: message,
      })
      return { ok: false, error: message }
    }
  }

  const processJobsConcurrently = async (jobsToRun) => {
    if (!jobsToRun.length) return
    const autoSelectSingle = jobsToRun.length === 1 && queueRef.current.length <= 1
    let cursor = 0
    let succeeded = 0
    let failed = 0
    let firstSuccess = null

    const worker = async () => {
      while (cursor < jobsToRun.length) {
        const currentIndex = cursor++
        const job = jobsToRun[currentIndex]
        const outcome = await runSingleJob(job, autoSelectSingle)
        if (outcome.ok) {
          succeeded += 1
          if (!firstSuccess) firstSuccess = { response: outcome.response, id: job.id }
        } else {
          failed += 1
        }
      }
    }

    const workerCount = Math.min(MAX_CONCURRENT_UPLOADS, jobsToRun.length)
    await Promise.all(Array.from({ length: workerCount }, () => worker()))

    if (!autoSelectSingle && firstSuccess && !documentResult) {
      selectDocumentForInspection(firstSuccess.response, firstSuccess.id)
    }

    if (jobsToRun.length === 1) {
      if (succeeded === 1) toast.success(`Successfully analyzed ${jobsToRun[0].name}`)
      else toast.error(`Failed to process ${jobsToRun[0].name}`)
    } else if (failed === 0) {
      toast.success(`Processed all ${succeeded} documents successfully.`)
    } else if (succeeded > 0) {
      toast.warning(`Batch finished: ${succeeded} succeeded, ${failed} failed.`)
    } else {
      toast.error(`All ${failed} documents failed to process.`)
    }
  }

  const addFilesToQueue = (fileList) => {
    const incoming = Array.from(fileList || [])
    if (!incoming.length) return
    const newItems = incoming.map(makeQueueItem)
    setQueue((prev) => [...prev, ...newItems])
  }

  const handleFileInputChange = (event) => {
    addFilesToQueue(event.target.files)
    event.target.value = ''
  }

  const handleDrop = (event) => {
    event.preventDefault()
    setIsDragging(false)
    if (event.dataTransfer?.files?.length) {
      addFilesToQueue(event.dataTransfer.files)
    }
  }

  const handleStartProcessing = async () => {
    const pendingJobs = queue.filter((item) => item.stage === 'queued')
    if (!pendingJobs.length) {
      toast.error('Please select at least one file or choose a demo preset.')
      return
    }
    await processJobsConcurrently(pendingJobs)
  }

  const handleRetryFailed = async () => {
    const failedJobs = queue.filter((item) => item.stage === 'failed')
    if (!failedJobs.length) return
    setQueue((prev) =>
      prev.map((item) => (item.stage === 'failed' ? { ...item, stage: 'queued', progress: 0, error: null } : item))
    )
    await processJobsConcurrently(failedJobs)
  }

  const handleRetrySingle = async (job) => {
    await processJobsConcurrently([job])
  }

  const handleRemoveJob = (jobId) => {
    setQueue((prev) => prev.filter((item) => item.id !== jobId))
    if (selectedJobId === jobId) {
      setSelectedJobId(null)
    }
  }

  const handleClearCompleted = () => {
    setQueue((prev) => prev.filter((item) => item.stage !== 'completed'))
  }

  const handleClearAll = () => {
    setQueue([])
    setSelectedJobId(null)
    setDocumentResult(null)
    setManualFields({})
  }

  const handleSelectPreset = async (preset, autoProcess = true) => {
    const file = new File([preset.text], preset.filename, { type: 'text/plain' })
    const job = makeQueueItem(file)
    setQueue((prev) => [job, ...prev])
    if (autoProcess) {
      toast.info(`Processing ${preset.label}...`)
      await runSingleJob(job, true)
    } else {
      toast.info(`Added ${preset.label} to queue. Click "Process" to run.`)
    }
  }

  const handleReviewSave = async () => {
    if (!documentResult || !documentResult.document_id) {
      toast.error('No processed document is available for review.')
      return
    }

    try {
      setReviewSaving(true)
      const response = await saveReview(documentResult.document_id, manualFields)
      toast.success('Review corrections saved successfully.')
      setDocumentResult((current) => ({ ...current, review_json: response }))
    } catch (error) {
      toast.error(error.response?.data?.detail || error.message || 'Review save failed.')
    } finally {
      setReviewSaving(false)
    }
  }

  const queuedCount = queue.filter((j) => j.stage === 'queued').length
  const activeCount = queue.filter((j) => j.stage === 'uploading' || j.stage === 'analyzing').length
  const completedCount = queue.filter((j) => j.stage === 'completed').length
  const failedCount = queue.filter((j) => j.stage === 'failed').length
  const isBatchBusy = activeCount > 0
  const overallProgress = queue.length
    ? Math.round(queue.reduce((acc, item) => acc + (item.progress || 0), 0) / queue.length)
    : 0

  return (
    <div className="page-enter">
      <PageHeader
        title="Intelligent Document Processing"
        subtitle="Upload single or bulk documents across Financial, Academic, Medical, Legal, or Administrative domains with concurrent OCR, ML classification, field extraction, and workflow validation."
      />

      {/* 1-Click Demo Presets */}
      <Card className="mb-6 border-slate-200 dark:border-slate-800 shadow-sm bg-gradient-to-r from-slate-50 via-white to-blue-50/30 dark:from-slate-900 dark:via-slate-900 dark:to-blue-950/20">
        <CardContent className="p-5">
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 mb-3">
            <div>
              <span className="text-xs font-bold uppercase tracking-wider text-blue-600 bg-blue-50 dark:bg-blue-950/60 px-2 py-0.5 rounded-md border border-blue-100 dark:border-blue-900">
                Live Viva / Demo Presets
              </span>
              <h3 className="text-sm font-semibold text-slate-800 dark:text-slate-100 mt-1">1-Click Multi-Domain Test Documents</h3>
            </div>
            <span className="text-xs text-slate-500 dark:text-slate-400">Click any preset to test end-to-end OCR and workflow triggers</span>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
            {DEMO_PRESETS.map((preset) => (
              <button
                key={preset.id}
                type="button"
                onClick={() => handleSelectPreset(preset, true)}
                disabled={isBatchBusy}
                className="flex flex-col items-start p-3 rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-blue-400 hover:shadow-md transition-all text-left group disabled:opacity-60"
              >
                <div className="flex items-center justify-between w-full mb-1.5">
                  <span className="text-xl">{preset.icon}</span>
                  <span className={cn('text-[10px] font-semibold px-2 py-0.5 rounded-full border', preset.badgeClass)}>
                    {preset.badge}
                  </span>
                </div>
                <div className="text-xs font-semibold text-slate-900 dark:text-slate-100 group-hover:text-blue-600 transition-colors">
                  {preset.label}
                </div>
                <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 font-mono truncate w-full">
                  {preset.filename}
                </div>
              </button>
            ))}
          </div>
        </CardContent>
      </Card>

      {/* Single & Bulk Upload Dropzone */}
      <Card>
        <CardContent className="p-6">
          <div className="flex flex-col gap-4 md:flex-row md:items-end">
            <div
              onDragOver={(e) => {
                e.preventDefault()
                setIsDragging(true)
              }}
              onDragLeave={() => setIsDragging(false)}
              onDrop={handleDrop}
              className={cn(
                'relative overflow-hidden flex-1 rounded-2xl border border-dashed p-5 transition-colors',
                isDragging
                  ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-950/30'
                  : 'border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/50'
              )}
            >
              {isBatchBusy && <div className="scan-line" />}
              <div className="flex items-center gap-3">
                <div className="rounded-xl bg-blue-100 dark:bg-blue-900/50 p-2 text-blue-700 dark:text-blue-300">
                  <UploadCloud className="h-5 w-5" />
                </div>
                <div>
                  <div className="font-medium text-slate-900 dark:text-slate-100">
                    Upload one or multiple documents for intelligent analysis
                  </div>
                  <div className="text-sm text-slate-500 dark:text-slate-400">
                    Drag & drop or browse PDF, PNG, JPG, JPEG, TIFF, BMP, TXT (processes up to {MAX_CONCURRENT_UPLOADS} concurrently)
                  </div>
                </div>
              </div>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                className="mt-4 block w-full text-sm text-slate-600 dark:text-slate-300 file:mr-4 file:rounded-xl file:border-0 file:bg-primary file:px-4 file:py-2 file:text-sm file:font-semibold file:text-white hover:file:bg-primary/90 cursor-pointer"
                accept=".pdf,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.txt"
                onChange={handleFileInputChange}
              />
            </div>
            <Button
              onClick={handleStartProcessing}
              disabled={queuedCount === 0 || isBatchBusy}
              className="active:scale-95 transition-transform"
            >
              {isBatchBusy ? (
                <>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  Analyzing ({activeCount} active)...
                </>
              ) : queuedCount > 1 ? (
                `Process ${queuedCount} documents`
              ) : (
                'Process document'
              )}
            </Button>
          </div>

          {/* Multi-Document Queue & Live Workflow Progress */}
          {queue.length > 0 && (
            <div className="mt-6 space-y-4">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-900/60 px-4 py-3">
                <div className="flex-1">
                  <div className="flex items-center justify-between text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1.5">
                    <span>
                      Upload &amp; Analysis Queue ({completedCount}/{queue.length} completed
                      {activeCount > 0 ? ` · ${activeCount} running` : ''}
                      {queuedCount > 0 ? ` · ${queuedCount} queued` : ''}
                      {failedCount > 0 ? ` · ${failedCount} failed` : ''})
                    </span>
                    <span>{overallProgress}%</span>
                  </div>
                  <div className="h-2 w-full rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
                    <div
                      className={cn(
                        'h-full rounded-full transition-all duration-300 ease-out',
                        isBatchBusy ? 'bg-blue-600 progress-sheen' : failedCount > 0 && completedCount === 0 ? 'bg-red-500' : 'bg-emerald-500'
                      )}
                      style={{ width: `${overallProgress}%` }}
                    />
                  </div>
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  {failedCount > 0 && (
                    <Button type="button" variant="secondary" onClick={handleRetryFailed} disabled={isBatchBusy} className="h-8 px-3 text-xs">
                      <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
                      Retry failed
                    </Button>
                  )}
                  {completedCount > 0 && (
                    <Button type="button" variant="secondary" onClick={handleClearCompleted} disabled={isBatchBusy} className="h-8 px-3 text-xs">
                      Clear done
                    </Button>
                  )}
                  <Button type="button" variant="secondary" onClick={handleClearAll} disabled={isBatchBusy} className="h-8 px-3 text-xs">
                    <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                    Clear all
                  </Button>
                </div>
              </div>

              <div className="grid gap-3">
                {queue.map((job) => {
                  const isRunning = job.stage === 'uploading' || job.stage === 'analyzing'
                  const isSelected = selectedJobId === job.id
                  const workflowRulesCount = job.result?.workflow?.triggered_rules?.length || 0
                  const confidenceScore = safeFloat(job.result?.confidence?.overall)

                  return (
                    <div
                      key={job.id}
                      className={cn(
                        'rounded-xl border p-4 transition-all',
                        isSelected
                          ? 'border-blue-500 bg-blue-50/40 dark:bg-blue-950/20 shadow-sm'
                          : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900'
                      )}
                    >
                      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                        <div className="flex items-start gap-3 min-w-0">
                          <div className="mt-0.5 shrink-0">
                            {job.stage === 'completed' && <CheckCircle2 className="h-5 w-5 text-emerald-600" />}
                            {job.stage === 'failed' && <XCircle className="h-5 w-5 text-red-600" />}
                            {isRunning && <Loader2 className="h-5 w-5 text-blue-600 animate-spin" />}
                            {job.stage === 'queued' && <Clock className="h-5 w-5 text-slate-400" />}
                          </div>

                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <FileText className="h-4 w-4 text-slate-400 shrink-0" />
                              <span className="font-medium text-sm text-slate-900 dark:text-slate-100 truncate">
                                {job.name}
                              </span>
                              <span className="text-xs text-slate-500 dark:text-slate-400">
                                ({formatBytes(job.size)})
                              </span>
                            </div>

                            {/* Live stage label or workflow summary */}
                            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs">
                              {job.stage === 'queued' && (
                                <span className="text-slate-500 dark:text-slate-400">Waiting in queue...</span>
                              )}
                              {job.stage === 'uploading' && (
                                <span className="font-medium text-blue-600 dark:text-blue-400">
                                  Uploading file ({job.progress}%)...
                                </span>
                              )}
                              {job.stage === 'analyzing' && (
                                <span className="font-medium text-indigo-600 dark:text-indigo-400">
                                  Analyzing document (OCR · ML classification · extraction · workflow rules)...
                                </span>
                              )}
                              {job.stage === 'completed' && job.result && (
                                <>
                                  <ClassificationBadge
                                    classification={job.result.classification}
                                    documentType={job.result.document_type}
                                  />
                                  <Badge variant={statusColors[job.result.status] || 'muted'}>
                                    {job.result.status || 'processed'}
                                  </Badge>
                                  {confidenceScore !== null && (
                                    <span className="text-slate-600 dark:text-slate-300 font-medium">
                                      Confidence: {(confidenceScore * 100).toFixed(0)}%
                                    </span>
                                  )}
                                  {workflowRulesCount > 0 && (
                                    <span className="text-amber-700 dark:text-amber-400 font-medium">
                                      · {workflowRulesCount} workflow rule{workflowRulesCount > 1 ? 's' : ''} triggered
                                    </span>
                                  )}
                                </>
                              )}
                              {job.stage === 'failed' && (
                                <span className="text-red-600 dark:text-red-400 font-medium">{job.error}</span>
                              )}
                            </div>
                          </div>
                        </div>

                        <div className="flex items-center gap-2 shrink-0 self-end sm:self-center">
                          {job.stage === 'completed' && job.result && (
                            <Button
                              type="button"
                              variant={isSelected ? 'primary' : 'secondary'}
                              onClick={() => selectDocumentForInspection(job.result, job.id)}
                              className="h-8 px-3 text-xs"
                            >
                              <Eye className="mr-1.5 h-3.5 w-3.5" />
                              {isSelected ? 'Inspecting' : 'Inspect'}
                            </Button>
                          )}
                          {job.stage === 'failed' && (
                            <Button
                              type="button"
                              variant="secondary"
                              onClick={() => handleRetrySingle(job)}
                              disabled={isBatchBusy}
                              className="h-8 px-3 text-xs"
                            >
                              <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
                              Retry
                            </Button>
                          )}
                          {!isRunning && (
                            <button
                              type="button"
                              onClick={() => handleRemoveJob(job.id)}
                              title="Remove from queue"
                              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-700 dark:hover:text-slate-200 transition-colors"
                            >
                              <X className="h-4 w-4" />
                            </button>
                          )}
                        </div>
                      </div>

                      {/* Smooth Per-Upload Progress Bar */}
                      <div className="mt-3 h-1.5 w-full rounded-full bg-slate-100 dark:bg-slate-800 overflow-hidden">
                        <div
                          className={cn(
                            'h-full rounded-full transition-all duration-300 ease-out',
                            job.stage === 'completed'
                              ? 'bg-emerald-500'
                              : job.stage === 'failed'
                              ? 'bg-red-500'
                              : isRunning
                              ? 'bg-gradient-to-r from-blue-500 via-indigo-500 to-blue-600 progress-sheen'
                              : 'bg-slate-300 dark:bg-slate-700'
                          )}
                          style={{ width: `${job.progress}%` }}
                        />
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {documentResult && (
        <div className="mt-8 space-y-8">
          <div className="grid gap-4 md:grid-cols-4">
            <StatCard label="Filename" value={documentResult.filename || '—'} hint="Document" accent="blue" />
            <StatCard
              label="Type"
              value={documentResult.document_type || 'unknown'}
              hint={documentResult.category || (documentResult.classification && documentResult.classification.category) || 'Domain'}
              accent="green"
            />
            <StatCard label="Status" value={documentResult.status || 'processed'} hint="Workflow" accent="slate" />
            <StatCard
              label="Confidence"
              value={typeof documentResult.classification?.confidence === 'number' ? `${(documentResult.classification.confidence * 100).toFixed(0)}%` : (safeFloat((documentResult.confidence || {}).overall) ? `${safeFloat((documentResult.confidence || {}).overall).toFixed(2)}` : 'N/A')}
              hint={documentResult.classification?.method === 'ml' ? 'ML Model' : 'Overall Quality'}
              accent="amber"
            />
          </div>

          <div className="grid gap-8 xl:grid-cols-[1.3fr_0.7fr]">
            <Card>
              <CardHeader className="flex flex-row items-center justify-between">
                <CardTitle className="flex items-center gap-2">
                  <span>Extracted information</span>
                  <span className={cn('text-xs font-semibold px-2 py-0.5 rounded-full border', categoryColors[documentResult.category || (documentResult.extracted_fields || {}).category || 'General'] || categoryColors.General)}>
                    {documentResult.category || (documentResult.extracted_fields || {}).category || 'General'}
                  </span>
                </CardTitle>
                <ClassificationBadge classification={documentResult.classification} documentType={documentResult.document_type} />
              </CardHeader>
              <CardContent>
                <div className="field-grid">
                  {Object.entries(documentResult.extracted_fields || {})
                    .filter(([key]) => key !== 'document_type' && key !== 'category')
                    .map(([key, value]) => (
                      <div key={key} className="rounded-xl border border-slate-200 bg-slate-50 p-3">
                        <div className="text-[10px] font-bold uppercase tracking-[0.12em] text-slate-500">{key.replace(/_/g, ' ')}</div>
                        <div className="mt-2 text-sm font-medium text-slate-900 break-words">
                          {Array.isArray(value)
                            ? (value.length > 0 ? value.join(', ') : <span className="text-slate-400 font-normal italic">Not available</span>)
                            : (value || <span className="text-slate-400 font-normal italic">Not available</span>)}
                        </div>
                      </div>
                    ))}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>Validation</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <Badge variant={documentResult.validation?.is_valid === false ? 'danger' : 'success'}>
                  {documentResult.validation?.is_valid === false ? 'Needs review' : 'Valid'}
                </Badge>
                {(documentResult.validation?.errors || []).map((item) => (
                  <div key={item} className="rounded-xl border border-red-200 bg-red-50 p-3 text-sm text-red-700">{item}</div>
                ))}
                {(documentResult.validation?.warnings || []).map((item) => (
                  <div key={item} className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-700">{item}</div>
                ))}
              </CardContent>
            </Card>
          </div>

          <div className="grid gap-6 xl:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle>Confidence signals</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                {Object.entries((documentResult.confidence || {}).signals || {}).map(([key, value]) => (
                  <div key={key}>
                    <div className="mb-1 flex items-center justify-between text-sm">
                      <span className="font-medium text-slate-700 capitalize">{key.replace(/_/g, ' ')}</span>
                      <span className="text-slate-500">{safeFloat(value)?.toFixed(2) || '0.00'}</span>
                    </div>
                    <div className="h-2.5 rounded-full bg-slate-200">
                      <div className="h-2.5 rounded-full bg-blue-600" style={{ width: `${Math.min(100, (safeFloat(value) || 0) * 100)}%` }} />
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>Human review</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                {Object.entries(manualFields).map(([key, value]) => (
                  <div key={key}>
                    <label className="mb-1.5 block text-sm font-medium text-slate-700 capitalize">{key.replace(/_/g, ' ')}</label>
                    <Input value={value || ''} onChange={(event) => setManualFields((current) => ({ ...current, [key]: event.target.value }))} />
                  </div>
                ))}
                <Button type="button" variant="secondary" onClick={handleReviewSave} disabled={reviewSaving}>
                  {reviewSaving ? <><Loader2 className="mr-2 h-4 w-4 animate-spin" />Saving...</> : 'Save corrections'}
                </Button>
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <CardTitle>Extracted text</CardTitle>
              <DownloadChunksButtons documentId={documentResult.document_id} filename={documentResult.filename} />
            </CardHeader>
            <CardContent>
              <Textarea value={documentResult.raw_text || ''} readOnly className="min-h-[180px]" />
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  )
}
