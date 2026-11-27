import { useEffect, useState } from "react";
import ScopePicker from "../ui/ScopePicker";
import HistoryPanel from "../ui/HistoryPanel";
import RatingStars from "../ui/RatingStars";
import EmptyState from "../ui/EmptyState";
import ErrorState from "../ui/ErrorState";
import Carousel from "../ui/Carousel";
import PhotoModal from "../ui/PhotoModal";
import ClusterModal from "../ui/ClusterModal";
import { downloadClusterImages } from "../utils/downloadClusterImages";
import { useToast } from "../hooks/useToast";
import { deletePhoto, getClusterResult, listLibraries, listShootings, runClustering } from "../api/client";

export default function ClusteringPage() {
  const [libraries, setLibraries] = useState([]);
  const [shootings, setShootings] = useState([]);
  const [libraryId, setLibraryId] = useState("");
  const [selectedShootings, setSelectedShootings] = useState([]);
  const [clusters, setClusters] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [selectedPhoto, setSelectedPhoto] = useState(null);
  const [selectedCluster, setSelectedCluster] = useState(null);
  const [downloading, setDownloading] = useState(false);
  const { addToast, ToastContainer } = useToast();
  const shootingId = selectedShootings.length === 1 ? selectedShootings[0] : "";

  useEffect(() => {
    let active = true;
    Promise.all([listLibraries(), listShootings()]).then(([libs, shots]) => {
      if (active) { setLibraries(libs.libraries || []); setShootings(shots.shootings || []); }
    }).catch((err) => active && setError(err.message || "Chargement impossible"));
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!shootingId) { setClusters([]); return undefined; }
    let active = true;
    getClusterResult(shootingId).then((payload) => active && setClusters(payload.clusters || []))
      .catch((err) => active && setError(err.message || "Résultat indisponible"));
    return () => { active = false; };
  }, [shootingId]);

  async function run() {
    setLoading(true); setError(null);
    try {
      const payload = await runClustering(shootingId);
      setClusters(payload.clusters || []);
      addToast(`${payload.clustered_photo_count} photo(s) regroupée(s).`);
    } catch (err) { setError(err.message || "Le clustering a échoué"); setClusters([]); }
    finally { setLoading(false); }
  }

  async function handleDeletePhoto(photo) {
    try {
      await deletePhoto(photo.id);
      setClusters((items) => items.map((cluster) => {
        const photos = cluster.photos.filter((item) => item.id !== photo.id);
        return { ...cluster, photos, count: photos.length };
      }).filter((cluster) => cluster.count));
      addToast("Photo supprimée.");
    } catch (err) { addToast(err.message || "Suppression impossible", "error"); }
  }

  async function handleDownload() {
    setDownloading(true);
    try { await downloadClusterImages(selectedCluster); addToast("Téléchargement lancé."); }
    catch (err) { addToast(err.message || "Téléchargement impossible", "error"); }
    finally { setDownloading(false); }
  }

  return <div className="pageGrid">
    <div className="fullRow"><div className="welcome"><div className="welcomeTitle">Tri automatique</div></div></div>
    <div className="leftCol">
      <ScopePicker libraries={libraries} shootings={shootings} libraryId={libraryId} setLibraryId={setLibraryId}
        selectedShootings={selectedShootings} setSelectedShootings={setSelectedShootings} />
      <div className="card"><div className="cardTitle">Regroupement visuel</div>
        <button className="btn primary" onClick={run} disabled={!shootingId || loading}>{loading ? "Analyse en cours…" : "Lancer"}</button>
        {!shootingId && <div className="mutedSmall" style={{ marginTop: 8 }}>Sélectionnez exactement un shooting indexé.</div>}
      </div>
    </div>
    <div className="rightCol"><HistoryPanel title="Historique — Tri automatique" items={[]} /></div>
    <div className="fullRow"><div className="card">
      <div className="cardHeader"><div><div className="cardTitle">Clusters</div><div className="cardSub">{clusters.length ? `${clusters.length} cluster(s)` : ""}</div></div></div>
      <div className="clusterGrid">
        {loading ? <div className="loadingBox" style={{ gridColumn: "1 / -1" }}><div className="spinner" /><div className="loadingText">Analyse des vecteurs…</div></div>
          : error ? <ErrorState title="Erreur d'analyse" message={error} onRetry={shootingId ? run : undefined} />
          : !clusters.length ? <EmptyState icon="🧩" title="Aucun cluster" tooltip="Lancez l'analyse d'un shooting indexé." />
          : clusters.map((cluster) => <div className="clusterCard" key={cluster.id}>
            <div className="clusterTop"><div className="clusterTheme">{cluster.theme}</div>
              <button className="mutedSmall cluster-count-clickable" type="button" onClick={() => setSelectedCluster(cluster)}>{cluster.count} photo(s)</button></div>
            <Carousel images={cluster.photos.map((photo) => photo.url)} onImageClick={(url) => setSelectedPhoto(cluster.photos.find((photo) => photo.url === url))} />
          </div>)}
      </div>
    </div></div>
    <div className="fullRow"><RatingStars featureName="Clustering" /></div>
    <PhotoModal isOpen={Boolean(selectedPhoto)} onClose={() => setSelectedPhoto(null)} photo={selectedPhoto} onDelete={handleDeletePhoto} />
    <ClusterModal isOpen={Boolean(selectedCluster)} onClose={() => setSelectedCluster(null)} cluster={selectedCluster} onDownload={handleDownload} isDownloading={downloading} />
    <ToastContainer />
  </div>;
}
