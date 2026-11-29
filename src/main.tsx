import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import './styles.css';
class ErrorBoundary extends React.Component<{children:React.ReactNode},{error:string}> { state={error:''}; static getDerivedStateFromError(error:Error){return {error:error.message};} render(){return this.state.error?<div className="fatal-error" role="alert"><h1>The workspace could not render.</h1><p>{this.state.error}</p><p>Existing backend data is unaffected. Reload or export localStorage before resetting the demo.</p><button onClick={()=>location.reload()}>Reload workspace</button></div>:this.props.children;} }
ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><ErrorBoundary><App/></ErrorBoundary></React.StrictMode>);
