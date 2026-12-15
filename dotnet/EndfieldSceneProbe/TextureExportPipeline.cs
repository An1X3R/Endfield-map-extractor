using System.Runtime.ExceptionServices;
using System.Diagnostics;
using AnimeStudio;
using SixLabors.ImageSharp;
using SixLabors.ImageSharp.Formats.Png;
using SixLabors.ImageSharp.PixelFormats;

internal static partial class Program
{
    private const PngCompressionLevel TexturePngCompressionLevel = PngCompressionLevel.Level1;
    private sealed record TextureEncodingResult(ExportRecord Record, TimeSpan SaveDuration,
        TimeSpan OpenDuration, TimeSpan WriteDuration, TimeSpan CloseDuration,
        TimeSpan RenameDuration, long WriteCalls, long WrittenBytes, TimeSpan OwnerDuration)
    {
        public TimeSpan PrepareDuration { get; init; }
    }
    private sealed record PendingTexture(int Index, Task<TextureEncodingResult> Result, long PixelBytes);

    private static List<ExportRecord> ExportTextures(IEnumerable<Texture2D> textures, int? total, string output, string textureDir,
        int workers, long pixelBudget, HelperProgress telemetry, CancellationToken cancellation)
    {
        if (workers is < 1 or > MaximumTextureWorkers)
            throw new ArgumentOutOfRangeException(nameof(workers), workers,
                $"Texture encoding requires 1..{MaximumTextureWorkers} workers");
        if (pixelBudget is < 1048576 or > MaximumTextureMemoryMiB * 1024L * 1024L)
            throw new ArgumentOutOfRangeException(nameof(pixelBudget), pixelBudget,
                $"Texture pixel budget must be between 1 and {MaximumTextureMemoryMiB} MiB");
        cancellation.ThrowIfCancellationRequested();
        var records = new List<ExportRecord?>(total ?? 0);
        var completedCount = 0;
        var pending = new List<PendingTexture>(workers);
        var paths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        long pendingBytes = 0;
        long peakPendingBytes = 0;
        var peakPendingCount = 0;
        var peakPendingWithOversizedImage = 0;
        long oversizedImages = 0;
        long writeCalls = 0;
        long writtenBytes = 0;
        long outOfOrderCompletions = 0;
        long workerSlotWaits = 0;
        long pixelBudgetWaits = 0;
        long independentCount = 0;
        var sourceFormats = new Dictionary<TextureFormat, long>();
        var initialAllocated = GC.GetTotalAllocatedBytes(false);
        var initialGcPause = GC.GetTotalPauseDuration();
        var initialCollections = Enumerable.Range(0, 3).Select(GC.CollectionCount).ToArray();
        var started = Stopwatch.GetTimestamp();
        ExceptionDispatchInfo? failure = null;
        if (total.HasValue)
            telemetry.Publish("texture_export", 0, total);
        PublishTextureMemory(telemetry, "before");

        void RecordCompletion(int index, TextureEncodingResult result)
        {
            if (records[index] is not null)
                throw new InvalidOperationException($"Texture result was completed twice: index={index}");
            records[index] = result.Record;
            completedCount++;
            telemetry.AddPhaseDuration("texture_prepare", result.PrepareDuration);
            telemetry.AddPhaseDuration("texture_png_save_sum", result.SaveDuration);
            telemetry.AddPhaseDuration("texture_encoder_owner_sum", result.OwnerDuration);
            telemetry.AddPhaseDuration("texture_file_open_sum", result.OpenDuration);
            telemetry.AddPhaseDuration("texture_stream_write_sum", result.WriteDuration);
            telemetry.AddPhaseDuration("texture_file_close_sum", result.CloseDuration);
            telemetry.AddPhaseDuration("texture_rename_sum", result.RenameDuration);
            writeCalls += result.WriteCalls;
            writtenBytes += result.WrittenBytes;
            if (failure is null && total.HasValue && completedCount % 100 == 0)
                telemetry.Publish("texture_export", completedCount, total);
        }

        try
        {
            foreach (var texture in textures)
            {
                var index = records.Count;
                records.Add(null);
                sourceFormats[texture.m_TextureFormat] = sourceFormats.GetValueOrDefault(texture.m_TextureFormat) + 1;
                cancellation.ThrowIfCancellationRequested();
                var bytes = texture.m_Width > 0 && texture.m_Height > 0
                    ? checked((long)texture.m_Width * texture.m_Height * 4) : 0;
                oversizedImages += bytes > pixelBudget ? 1 : 0;
                // Readers with shared positions must finish decoding on the producer thread.
                // An image larger than the budget drains the queue and runs alone.
                while (pending.Count > 0 && (pending.Count >= workers || pendingBytes + bytes > pixelBudget))
                {
                    var waitPhase = pending.Count >= workers ? "texture_worker_slot_wait" : "texture_pixel_budget_wait";
                    if (pending.Count >= workers) workerSlotWaits++;
                    else pixelBudgetWaits++;
                    var waitStarted = Stopwatch.GetTimestamp();
                    var next = FirstCompletedTexture(pending);
                    if (pending.IndexOf(next) > 0) outOfOrderCompletions++;
                    pending.Remove(next);
                    pendingBytes -= next.PixelBytes;
                    var result = next.Result.GetAwaiter().GetResult();
                    telemetry.AddPhaseDuration(waitPhase, Stopwatch.GetElapsedTime(waitStarted));
                    RecordCompletion(next.Index, result);
                }
                cancellation.ThrowIfCancellationRequested();
                var path = Path.Combine(textureDir, UniqueFileName(texture, ".png"));
                if (!paths.Add(path))
                    throw new IOException($"Texture output identity collides: source={texture.assetsFile.fileName}, pathId={texture.m_PathID}, path={path}");
                var reference = TextureReference(texture);
                var pixels = IndependentTextureData(texture);
                Task<TextureEncodingResult> task;
                if (pixels.Array is not null)
                {
                    independentCount++;
                    task = Task.Run(() => EncodeIndependentTexture(texture, pixels, reference, output, path, cancellation));
                }
                else
                {
                    var decoded = DecodeTexture(texture);
                    task = Task.Run(() => WriteDecodedTexture(decoded, reference, output, path, cancellation));
                }
                pending.Add(new PendingTexture(index, task, bytes));
                pendingBytes += bytes;
                peakPendingBytes = Math.Max(peakPendingBytes, pendingBytes);
                peakPendingCount = Math.Max(peakPendingCount, pending.Count);
                if (pending.Any(owner => owner.PixelBytes > pixelBudget))
                    peakPendingWithOversizedImage = Math.Max(peakPendingWithOversizedImage, pending.Count);
            }
        }
        catch (Exception error)
        {
            failure = ExceptionDispatchInfo.Capture(error);
        }
        finally
        {
            // Join every owner before propagating cancellation/errors; each worker disposes its image.
            while (pending.Count > 0)
            {
                var next = pending[0];
                pending.RemoveAt(0);
                try
                {
                    var waitStarted = Stopwatch.GetTimestamp();
                    var result = next.Result.GetAwaiter().GetResult();
                    telemetry.AddPhaseDuration("texture_final_join_wait", Stopwatch.GetElapsedTime(waitStarted));
                    RecordCompletion(next.Index, result);
                }
                catch (Exception error)
                {
                    failure ??= ExceptionDispatchInfo.Capture(error);
                }
            }
            telemetry.AddPhaseDuration(total.HasValue ? "texture_export_wall" : "load_parse_and_texture_wall",
                Stopwatch.GetElapsedTime(started));
            telemetry.SetPhaseCounter("texture_peak_pending_images", peakPendingCount);
            telemetry.SetPhaseCounter("texture_independent_count", independentCount);
            telemetry.SetPhaseCounter("texture_peak_pending_images_with_oversized_image", peakPendingWithOversizedImage);
            telemetry.SetPhaseCounter("texture_peak_pending_pixel_bytes", peakPendingBytes);
            telemetry.SetPhaseCounter("texture_oversized_images_admitted_alone", oversizedImages);
            telemetry.SetPhaseCounter("texture_stream_write_calls", writeCalls);
            telemetry.SetPhaseCounter("texture_stream_written_bytes", writtenBytes);
            telemetry.SetPhaseCounter("texture_png_compression_level", (int)TexturePngCompressionLevel);
            telemetry.SetPhaseCounter("texture_out_of_order_completions", outOfOrderCompletions);
            telemetry.SetPhaseCounter("texture_worker_slot_waits", workerSlotWaits);
            telemetry.SetPhaseCounter("texture_pixel_budget_waits", pixelBudgetWaits);
            foreach (var format in sourceFormats.OrderBy(row => row.Key))
                telemetry.SetPhaseCounter($"texture_source_format_{format.Key}_count", format.Value);
            telemetry.AddPhaseDuration("texture_gc_pause", GC.GetTotalPauseDuration() - initialGcPause);
            telemetry.SetPhaseCounter("texture_managed_allocated_bytes_approximate", GC.GetTotalAllocatedBytes(false) - initialAllocated);
            for (var generation = 0; generation < 3; generation++)
                telemetry.SetPhaseCounter($"texture_gc_generation_{generation}_collections", GC.CollectionCount(generation) - initialCollections[generation]);
            PublishTextureMemory(telemetry, "after");
        }
        failure?.Throw();
        cancellation.ThrowIfCancellationRequested();
        telemetry.Publish("texture_export", completedCount, total ?? records.Count);
        return records.Select((record, index) => record ?? throw new InvalidOperationException(
            $"Texture export result is missing: index={index}")).ToList();
    }

    private static PendingTexture FirstCompletedTexture(IReadOnlyList<PendingTexture> pending)
    {
        if (pending.Count == 0)
            throw new ArgumentException("Texture completion requires at least one owner", nameof(pending));
        // Already finished owners free capacity immediately, irrespective of input order.
        var completed = pending.FirstOrDefault(owner => owner.Result.IsCompleted);
        if (completed is not null)
            return completed;
        var result = Task.WhenAny(pending.Select(owner => owner.Result)).GetAwaiter().GetResult();
        return pending.First(owner => owner.Result == result);
    }

    private static void PublishTextureMemory(HelperProgress telemetry, string phase)
    {
        var memory = GC.GetGCMemoryInfo();
        telemetry.SetPhaseCounter($"texture_managed_heap_estimate_{phase}_bytes", GC.GetTotalMemory(false));
        telemetry.SetPhaseCounter($"texture_last_gc_heap_{phase}_bytes", memory.HeapSizeBytes);
        telemetry.SetPhaseCounter($"texture_last_gc_committed_{phase}_bytes", memory.TotalCommittedBytes);
    }

    private static ArraySegment<byte> IndependentTextureData(Texture2D texture)
    {
        var data = texture.m_StreamData;
        if (string.IsNullOrEmpty(data?.path) || data.size == 0 ||
            !ResourceReaders(texture.assetsFile.assetsManager).TryGetValue(Path.GetFileName(data.path), out var resource) ||
            resource.BaseStream is not MemoryStream stream || !stream.TryGetBuffer(out var bytes))
            return default;
        if (data.offset < 0 || data.offset > bytes.Count - (long)data.size)
            throw new InvalidDataException($"Texture stream range outside resource: path={data.path}, offset={data.offset}, size={data.size}, available={bytes.Count}");
        return bytes.Slice((int)data.offset, (int)data.size);
    }

    private static TextureEncodingResult EncodeIndependentTexture(Texture2D texture, ArraySegment<byte> pixels,
        AssetRef reference, string output, string path, CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        // Each texture has one queue owner. The immutable slice outlives the batch's shared reader.
        using var source = new BinaryReader(new MemoryStream(pixels.Array!, pixels.Offset, pixels.Count, writable: false));
        var original = texture.image_data;
        (Image<Bgra32>? Image, string? Error, TimeSpan Duration) decoded;
        try
        {
            texture.image_data = new ResourceReader(source, 0, pixels.Count);
            decoded = DecodeTexture(texture);
        }
        finally
        {
            texture.image_data = original;
        }
        return WriteDecodedTexture(decoded, reference, output, path, cancellation);
    }

    private static (Image<Bgra32>? Image, string? Error, TimeSpan Duration) DecodeTexture(Texture2D texture)
    {
        var started = Stopwatch.GetTimestamp();
        try
        {
            var image = texture.ConvertToImage(true);
            return (image, image is null ? "Texture decoder returned no image" : null, Stopwatch.GetElapsedTime(started));
        }
        catch (Exception error) when (error is InvalidDataException or IOException or NotSupportedException
            or ArgumentException or OverflowException or InvalidOperationException or InvalidImageContentException)
        {
            return (null, error.Message, Stopwatch.GetElapsedTime(started));
        }
    }

    private static TextureEncodingResult WriteDecodedTexture(
        (Image<Bgra32>? Image, string? Error, TimeSpan Duration) decoded,
        AssetRef reference, string output, string path, CancellationToken cancellation)
    {
        var result = decoded.Image is null
            ? new TextureEncodingResult(new ExportRecord(reference, null, decoded.Error),
                TimeSpan.Zero, TimeSpan.Zero, TimeSpan.Zero, TimeSpan.Zero, TimeSpan.Zero, 0, 0, TimeSpan.Zero)
            : WriteTextureImage(decoded.Image, reference, output, path, cancellation);
        return result with { PrepareDuration = decoded.Duration };
    }

    private static TextureEncodingResult WriteTextureImage(Image<Bgra32> image, AssetRef reference, string output,
        string path, CancellationToken cancellation)
    {
        var ownerStarted = Stopwatch.GetTimestamp();
        TextureWriteStream? stream = null;
        var saveDuration = TimeSpan.Zero;
        var renameDuration = TimeSpan.Zero;
        ExportRecord record;
        try
        {
            using (image)
            {
                cancellation.ThrowIfCancellationRequested();
                var partial = path + ".partial";
                stream = new TextureWriteStream(partial);
                var saveStarted = Stopwatch.GetTimestamp();
                using (stream)
                    image.SaveAsPng(stream, new PngEncoder { CompressionLevel = TexturePngCompressionLevel });
                saveDuration = Stopwatch.GetElapsedTime(saveStarted);
                cancellation.ThrowIfCancellationRequested();
                // The manifest can only reference complete PNG files, never interrupted encoder output.
                var renameStarted = Stopwatch.GetTimestamp();
                File.Move(partial, path);
                renameDuration = Stopwatch.GetElapsedTime(renameStarted);
            }
            record = new ExportRecord(reference, Path.GetRelativePath(output, path), null);
        }
        catch (Exception error) when (error is not (OperationCanceledException or OutOfMemoryException))
        {
            record = new ExportRecord(reference, null, error.Message);
        }
        return new TextureEncodingResult(record, saveDuration, stream?.OpenDuration ?? TimeSpan.Zero,
            stream?.WriteDuration ?? TimeSpan.Zero, stream?.CloseDuration ?? TimeSpan.Zero,
            renameDuration, stream?.WriteCalls ?? 0, stream?.WrittenBytes ?? 0, Stopwatch.GetElapsedTime(ownerStarted));
    }
}
