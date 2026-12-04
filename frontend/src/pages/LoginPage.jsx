import { useState } from "react";
import { useNavigate } from "react-router-dom";

export default function LoginPage() {
  const nav = useNavigate();
  const [email, setEmail] = useState("");

  function submit(e) {
    e.preventDefault();
    localStorage.setItem("mpx_token", "dev-token");
    localStorage.setItem("mpx_user", JSON.stringify({ email }));
    nav("/app/libraries");
  }

  return (
    <div className="auth">
      <div className="authLayout">
        <div className="authBrand">
          <div className="authLogo">
            <img src="/Logo/logotransparent3.png" alt="Multipix" />
          </div>
          <div className="authTitle">Multipix</div>
          <div className="authSub">
            Ouvre une session locale pour gérer tes bibliothèques et tes recherches.
          </div>
        </div>

        <div className="card authCard">
          <form className="authForm" onSubmit={submit}>
            <label className="field">
              Email
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="ex: prenom.nom@exemple.fr"
              />
            </label>
            <div className="mutedSmall">
              Cette version locale n'utilise pas encore de compte ni de mot de passe.
            </div>
            <button className="btn primary">Ouvrir la session locale</button>
          </form>
        </div>
      </div>
    </div>
  );
}
