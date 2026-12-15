using System.Diagnostics;
using System.Runtime.CompilerServices;
using AnimeStudio;

internal static partial class Program
{
    private const int SceneBatchSize = 512;

    // The pinned loader clears its duplicate filter between LoadFiles calls,
    // but keeps its global CAB index and its resource streams.
    [UnsafeAccessor(UnsafeAccessorKind.Field, Name = "assetsFileListHash")]
    private static extern ref HashSet<string> LoadedFileNames(AssetsManager manager);

    [UnsafeAccessor(UnsafeAccessorKind.Field, Name = "resourceFileReaders")]
    private static extern ref Dictionary<string, BinaryReader> ResourceReaders(AssetsManager manager);

    private static IEnumerable<Texture2D> LoadSceneBatches(AssetsManager manager, string[] files,
        HelperProgress telemetry, CancellationToken cancellation)
    {
        var resources = ResourceReaders(manager);
        var trees = new Dictionary<(int, Guid), TypeTree>();
        var deferred = new List<SerializedFile>();
        var completed = 0;
        long releasedBytes = 0;
        long releasedStreams = 0;
        telemetry.Publish("load_unpack", 0, files.Length);
        foreach (var batch in files.Chunk(SceneBatchSize))
        {
            cancellation.ThrowIfCancellationRequested();
            var loadStart = Stopwatch.GetTimestamp();
            var start = manager.assetsFileList.Count;
            LoadedFileNames(manager).UnionWith(manager.assetsFileList.Select(file => file.fileName));
            manager.LoadFiles(batch);
            var local = new List<SerializedFile>();
            for (int i = start; i < manager.assetsFileList.Count; i++)
            {
                var file = manager.assetsFileList[i];
                ShareTypeTrees(file.m_Types, trees);
                if (file.m_RefTypes is not null)
                    ShareTypeTrees(file.m_RefTypes, trees);
                // Mesh streams and inter-file references must wait for the full CAB index.
                if (file.m_Objects.Any(obj => obj.classID == (int)ClassIDType.Texture2D)
                    && file.m_Objects.All(obj => (ClassIDType)obj.classID is ClassIDType.Texture2D
                        or ClassIDType.AssetBundle or ClassIDType.Material or ClassIDType.Sprite or ClassIDType.MonoBehaviour)
                    && resources.TryGetValue(file.fileName + ".resS", out var reader)
                    && reader.BaseStream is MemoryStream memory && memory.TryGetBuffer(out _))
                    local.Add(file);
                else
                    deferred.Add(file);
            }
            telemetry.AddPhaseDuration("bundle_load", Stopwatch.GetElapsedTime(loadStart));
            var parseStart = Stopwatch.GetTimestamp();
            ReadSceneFiles(manager, local);
            telemetry.AddPhaseDuration("local_texture_parse", Stopwatch.GetElapsedTime(parseStart));
            foreach (var file in local)
            {
                var name = file.fileName + ".resS";
                foreach (var texture in file.Objects.OfType<Texture2D>())
                {
                    var data = texture.m_StreamData;
                    if (data is null || !StringComparer.OrdinalIgnoreCase.Equals(Path.GetFileName(data.path), name))
                        continue;
                    yield return texture;
                }
                var current = resources[name];
                var length = current.BaseStream.Length;
                resources[name] = new BinaryReader(new SceneResourceStream(file.originalPath, name, length));
                current.Dispose();
                releasedBytes += length;
                releasedStreams++;
            }
            completed += batch.Length;
            telemetry.Publish("load_unpack", completed, files.Length);
        }
        telemetry.SetPhaseCounter("scene_shared_type_trees", trees.Count);
        telemetry.SetPhaseCounter("scene_released_streams", releasedStreams);
        telemetry.SetPhaseCounter("scene_released_bytes", releasedBytes);
        cancellation.ThrowIfCancellationRequested();
        ParseSceneObjects(manager, deferred, telemetry);
        foreach (var file in manager.assetsFileList)
        {
            var name = file.fileName + ".resS";
            var streamed = resources.TryGetValue(name, out var reader) && reader.BaseStream is SceneResourceStream;
            foreach (var texture in file.Objects.OfType<Texture2D>())
                if (!streamed || !StringComparer.OrdinalIgnoreCase.Equals(Path.GetFileName(texture.m_StreamData?.path), name))
                    yield return texture;
        }
        telemetry.SetPhaseCounter("scene_reopened_streams", resources.Values.Count(reader =>
            reader.BaseStream is SceneResourceStream { IsLoaded: true }));
    }

    private static void ReadSceneFiles(AssetsManager manager, List<SerializedFile> files)
    {
        var all = manager.assetsFileList;
        try
        {
            manager.assetsFileList = files;
            InvokeManagerPhase(ReadAssetsMethod, manager);
        }
        finally
        {
            manager.assetsFileList = all;
        }
    }

    private static void ParseSceneObjects(AssetsManager manager, List<SerializedFile> files, HelperProgress telemetry)
    {
        var total = manager.assetsFileList.Sum(file => file.m_Objects.Count);
        var parsed = ReferenceEquals(files, manager.assetsFileList) ? 0 : total - files.Sum(file => file.m_Objects.Count);
        telemetry.Publish("object_parse", parsed, total);
        ReadSceneFiles(manager, files);
        InvokeManagerPhase(ProcessAssetsMethod, manager);
        telemetry.Publish("object_parse", total, total);
    }

    private static void ShareTypeTrees(List<SerializedType> types, Dictionary<(int, Guid), TypeTree> trees)
    {
        foreach (var type in types)
        {
            if (type.m_Type is not { } tree || type.m_OldTypeHash is not { Length: 16 } hash)
                continue;
            var key = (type.classID, new Guid(hash));
            if (!trees.TryGetValue(key, out var prior))
                trees.Add(key, tree);
            else if (SameTree(prior, tree))
                type.m_Type = prior;
        }
    }

    private static bool SameTree(TypeTree left, TypeTree right)
    {
        if (left.m_Nodes.Count != right.m_Nodes.Count ||
            !left.m_StringBuffer.AsSpan().SequenceEqual(right.m_StringBuffer))
            return false;
        for (var i = 0; i < left.m_Nodes.Count; i++)
        {
            var a = left.m_Nodes[i];
            var b = right.m_Nodes[i];
            if (a.m_Level != b.m_Level || a.m_Type != b.m_Type || a.m_Name != b.m_Name ||
                a.m_ByteSize != b.m_ByteSize || a.m_Index != b.m_Index || a.m_TypeFlags != b.m_TypeFlags ||
                a.m_Version != b.m_Version || a.m_MetaFlag != b.m_MetaFlag || a.m_RefTypeHash != b.m_RefTypeHash ||
                a.m_TypeStrOffset != b.m_TypeStrOffset || a.m_NameStrOffset != b.m_NameStrOffset)
                return false;
        }
        return true;
    }

    // A different CAB can still request this sidecar after its own textures are done.
    private sealed class SceneResourceStream(string path, string name, long length) : Stream
    {
        private Stream? data;
        private Stream Data => data ??= Open();
        public bool IsLoaded => data is not null;
        public override bool CanRead => true;
        public override bool CanSeek => true;
        public override bool CanWrite => false;
        public override long Length => length;
        public override long Position { get => Data.Position; set => Data.Position = value; }
        public override int Read(byte[] buffer, int offset, int count) => Data.Read(buffer, offset, count);
        public override int Read(Span<byte> buffer) => Data.Read(buffer);
        public override long Seek(long offset, SeekOrigin origin) => Data.Seek(offset, origin);
        public override void Flush() { }
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        protected override void Dispose(bool disposing)
        {
            if (disposing) data?.Dispose();
            base.Dispose(disposing);
        }

        private Stream Open()
        {
            using var reader = new FileReader(path);
            var archive = new VFSFile(reader, path, GameType.ArknightsEndfield);
            var entry = archive.fileList.Single(item => StringComparer.OrdinalIgnoreCase.Equals(item.fileName, name));
            if (entry.stream.Length != length)
                throw new InvalidDataException($"Resource changed after loading: file={path}, stream={name}, expected={length}, actual={entry.stream.Length}");
            return entry.stream;
        }
    }
}
