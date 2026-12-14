import "./register.scss";
import { Link, useNavigate } from "react-router-dom";
import { useState } from "react";
import idmServiceApi from "../../lib/api";
import { IdmCreateAccountRequest } from "../../api/src";

function Register() {
  const [error, setError] = useState("");
  const [isLoading, setIsLoading] = useState(false);

  const navigate = useNavigate();

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setIsLoading(true);
    const formData = new FormData(e.target);

    const request = new IdmCreateAccountRequest();
    request.accountName = formData.get("accountName");
    request.password = formData.get("password");

    try {
      idmServiceApi.idmServiceCreateAccount(request);

      navigate("/login");
    } catch (err) {
      setError(err.response.data);
    } finally {
      setIsLoading(false);
    }
  };
  return (
    <div className="registerPage">
      <div className="formContainer">
        <form onSubmit={handleSubmit}>
          <h1>创建账号</h1>
          <input name="accountName" type="text" placeholder="账号，6 到 32 位字母或数字" minLength={6} maxLength={32} required />
          <input name="password" type="password" placeholder="密码，6 到 32 位字母或数字" minLength={6} maxLength={32} required />
          <button disabled={isLoading}>注册</button>
          {error && <span>{error}</span>}
          <Link to="/login">已有账号？</Link>
        </form>
      </div>
    </div>
  );
}

export default Register;
