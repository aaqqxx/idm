import { useContext } from "react";
import "./navbar.scss";
import { useNavigate } from "react-router-dom";
import { AuthContext } from "../../context/AuthContext";

function Navbar() {
  const { currentUser, updateUser } = useContext(AuthContext);
  const navigate = useNavigate();

  function handleLogoutClick() {
    localStorage.removeItem("user");
    updateUser(null);
    navigate("/");
  }

  return (
    <nav>
      <div className="left">
        <a href="/">
          <span className="logo">下载管理</span>
        </a>
      </div>
      <div className="right">
        {currentUser ? (
          <>
            <button
              type="button"
              className="newDownloadTaskButton"
              onClick={() => window.dispatchEvent(new Event("idm-new-download"))}
            >
              新建下载
            </button>
            <div className="user">
              <span className="userName">{currentUser.accountName}</span>
              <button type="button" className="logoutButton" onClick={handleLogoutClick}>
                退出
              </button>
            </div>
          </>
        ) : (
          <>
            <a href="/login" className="signinLink">登录</a>
            <a href="/register" className="registerLink">注册</a>
          </>
        )}
      </div>
    </nav>
  );
}

export default Navbar;
